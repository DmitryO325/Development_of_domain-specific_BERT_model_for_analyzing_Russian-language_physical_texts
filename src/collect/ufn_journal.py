"""Разбор публичного русского архива УФН без сети и угадывания адресов PDF."""

from __future__ import annotations

import codecs
import logging
import re

from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from .base import Document

SOURCE_ID = "ufn"
START_URL = "https://ufn.ru/ru/articles/"
ALLOWED_ORIGINS = ("https://ufn.ru",)
DEFAULT_ENCODING = "utf-8"
JOURNAL_NAME = "Успехи физических наук"
LOGGER = logging.getLogger(__name__)

YEAR = r"[12][0-9]{3}"
ISSUE = r"(?:[1-9]|1[0-2])"
ARCHIVE_PATH = re.compile(rf"/ru/articles/(?:{YEAR}(?:-{YEAR})?/)?")
ISSUE_PATH = re.compile(rf"/ru/articles/({YEAR})/({ISSUE})/")
ARTICLE_PATH = re.compile(rf"/ru/articles/({YEAR})/({ISSUE})/([a-z])/")
PACS_CODE = re.compile(
    r"[0-9]{2}\.[0-9]{2}\.?\s*"
    r"(?:[+−-][A-Za-zА-Яа-я]?|[A-Za-zА-Яа-я](?:[A-Za-zА-Яа-я]|\s*[+−-])?)"
)
LEGACY_PDF_PATH = re.compile(
    rf"/ufn(?P<year>{YEAR})/ufn(?P=year)_(?P<issue>{ISSUE})/Russian/"
    r"(?P<filename>r[0-9]{3,4}[a-z])\.pdf"
)
PDF_PATH = re.compile(
    rf"/ufn(?P<year>{YEAR}|[0-9]{{2}})/ufn(?P=year)_(?P<issue>{ISSUE})/Russian/"
    r"(?P<filename>r[0-9]{3,6}[a-z](?:_min)?)\.pdf"
)
ORAL_AGENDA_PATH = re.compile(
    rf"/ufn(?P<year>[0-9]{{2}})/ufn(?P=year)_(?P<issue>{ISSUE})/Russian/"
    r"ustny_ufn(?P=year)(?P=issue)\.pdf"
)

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}
BLOCK_TAGS = {"br", "div", "h1", "h2", "h3", "li", "p", "section", "td", "tr"}
HIDDEN_TAGS = {"script", "style", "noscript", "template"}
META_ATTRIBUTES = re.compile(rb"\s+([A-Za-z][A-Za-z0-9_-]*)\s*=\s*([\"'])(.*?)\2", re.DOTALL)
SUBSCRIPTION_NOTICE = "Полный текст предоставляется по подписке"
NOBEL_SECTION = "Нобелевские лекции по физике"
ORAL_SECTION = "Устный выпуск журнала «Успехи физических наук»"
ORAL_MINIMUM_LABEL = 'Повестка, "Физический минимум"'
CONFERENCE_RUBRIC_PATH = "/ru/rubrics/conferences-and-symposia/"


def _is_hidden(tag: str, attributes: dict[str, str]) -> bool:
    """Исключить служебные узлы и явно скрытые элементы вместе с их содержимым."""

    style = re.sub(r"\s+", "", attributes.get("style", "").lower())

    return (
        tag in HIDDEN_TAGS or "hidden" in attributes or
        attributes.get("aria-hidden", "").lower() == "true" or
        re.search(
            r"(?:^|;)(?:display:none|visibility:(?:hidden|collapse))(?:!important)?(?:;|$)",
            style,
        ) is not None
    )


def _broken_keywords_span(body: bytes, error_position: int) -> tuple[int, int] | None:
    """Найти повреждение только внутри значения content служебных keywords."""

    head = re.search(rb"<head(?:\s[^<>]*)?>(.*?)</head\s*>", body, re.IGNORECASE | re.DOTALL)

    if head is None or not head.start(1) <= error_position < head.end(1):
        return

    for tag in re.finditer(rb"<meta\b[^<>]*>", head.group(1), re.IGNORECASE):
        start = head.start(1) + tag.start()
        end = head.start(1) + tag.end()

        if not start <= error_position < end:
            continue

        prefix = _PageParser()
        prefix.feed(body[:start].decode("utf-8", errors="strict"))

        if (
            prefix.rawdata or not any(element.tag == "head" for element in prefix.stack) or
            any(element.tag in HIDDEN_TAGS for element in prefix.stack)
        ):
            return

        attributes: dict[bytes, bytes] = {}
        content_span = None
        position = len(b"<meta")

        for attribute in META_ATTRIBUTES.finditer(tag.group()):
            name = attribute.group(1).lower()

            if attribute.start() != position or name in attributes:
                return

            attributes[name] = attribute.group(3)
            position = attribute.end()

            if name == b"content":
                content_span = (start + attribute.start(3), start + attribute.end(3))

        if (
            tag.group()[position:].strip() not in {b">", b"/>"} or
            set(attributes) != {b"name", b"content"} or
            attributes[b"name"].lower() != b"keywords" or
            content_span is None or
            not content_span[0] <= error_position < content_span[1]
        ):
            return

        return start, end


def decode_body(body: bytes, encoding: str) -> str:
    """Строго декодировать HTML, исключая только повреждённые SEO-keywords."""

    if not isinstance(body, bytes) or not isinstance(encoding, str) or not encoding:
        raise ValueError("Ожидаются байты HTML УФН и непустое имя кодировки")

    removed = 0

    while True:
        try:
            html = body.decode(encoding, errors="strict")

        except UnicodeDecodeError as exception:
            if codecs.lookup(encoding).name != "utf-8":
                raise

            span = _broken_keywords_span(body, exception.start)

            if span is None:
                raise

            # Подтверждённый дефект сайта затрагивает только SEO, не метаданные статьи.
            body = body[:span[0]] + body[span[1]:]
            removed += 1

        else:
            if removed:
                LOGGER.warning(
                    "УФН: исключено повреждённых SEO-meta keywords при разборе: %s; "
                    "исходные байты сохранены без изменений", removed,
                )

            return html


@dataclass
class _Element:
    """HTML-элемент с атрибутами и текстом дочерних узлов."""

    tag: str
    attributes: dict[str, str]
    children: list[_Element | str] = field(default_factory=list)

    def text(self, *, exclude_superscripts: bool = False) -> str:
        """Прочитать видимый текст, исключая сценарии и надстрочные аффилиации."""

        if _is_hidden(self.tag, self.attributes) or (exclude_superscripts and self.tag == "sup"):
            return ""

        if self.tag == "img":
            return self.attributes.get("alt", "")

        text = "".join(
            child.text(exclude_superscripts=exclude_superscripts)
            if isinstance(child, _Element) else child
            for child in self.children
        )

        return f" {text} " if self.tag in BLOCK_TAGS else text


class _PageParser(HTMLParser):
    """Прочитать HTML без исполнения сценариев и загрузки внешних ресурсов."""

    def __init__(self) -> None:
        """Создать дерево и список видимых элементов в порядке страницы."""

        super().__init__(convert_charrefs=True)
        self.root = _Element("root", {})
        self.elements: list[_Element] = []
        self.stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Добавить элемент, исключив вложенные в служебные блоки ссылки."""

        element = _Element(tag, {name: value or "" for name, value in attrs})
        self.stack[-1].children.append(element)

        if not _is_hidden(tag, element.attributes) and not any(
            _is_hidden(parent.tag, parent.attributes) for parent in self.stack
        ):
            self.elements.append(element)

        if tag not in VOID_TAGS:
            self.stack.append(element)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Разобрать самозакрывающийся элемент без незавершённого контейнера."""

        self.handle_starttag(tag, attrs)

        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        """Закрыть ближайший открытый контейнер с указанным именем."""

        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data: str) -> None:
        """Сохранить текст внутри текущего элемента."""

        self.stack[-1].children.append(data)


def _parse_html(html: str) -> _PageParser:
    """Проверить непустой строковый вход и разобрать страницу УФН."""

    if not isinstance(html, str) or not html.strip():
        raise ValueError("HTML страницы УФН должен быть непустой строкой")

    parser = _PageParser()
    parser.feed(html)
    parser.close()

    return parser


def _safe_reference(reference: str) -> bool:
    """Отклонить неоднозначное кодирование и обход пути до вызова urljoin."""

    if (
        not isinstance(reference, str) or not reference or
        any(character.isspace() or ord(character) < 32 or ord(character) == 127
            for character in reference) or
        any(character in reference for character in "?#\\%")
    ):
        return False

    try:
        parsed = urlsplit(reference)

    except ValueError:
        return False

    return not any(part in {".", ".."} for part in parsed.path.split("/"))


def classify_url(url: str) -> str | None:
    """Распознать известные пути русского архива, исключив служебные страницы."""

    if not _safe_reference(url):
        return

    parsed = urlsplit(url)

    if f"{parsed.scheme}://{parsed.netloc}" not in ALLOWED_ORIGINS:
        return

    for kind, pattern in (
        ("archive", ARCHIVE_PATH), ("issue", ISSUE_PATH),
        ("article", ARTICLE_PATH), ("pdf", PDF_PATH), ("pdf", ORAL_AGENDA_PATH),
    ):
        if pattern.fullmatch(parsed.path):
            return kind


def _resolve_link(reference: str, page_url: str) -> str | None:
    """Разрешить только опубликованную ссылку в подтверждённой области сайта."""

    if not _safe_reference(reference):
        return

    url = urljoin(page_url, reference)

    return url if classify_url(url) is not None else None


def extract_links(html: str, page_url: str) -> list[str]:
    """Собрать уникальные явные ссылки в исходном порядке без генерации адресов."""

    if classify_url(page_url) not in {"archive", "issue", "article"}:
        raise ValueError("Ожидается адрес русской HTML-страницы УФН")

    parser = _parse_html(html)
    urls: list[str] = []

    for element in parser.elements:
        if element.tag != "a":
            continue

        url = _resolve_link(element.attributes.get("href", ""), page_url)

        if url is not None and url not in urls:
            urls.append(url)

    return urls


def _compact(text: str) -> str:
    """Убрать отступы разметки, сохранив символы исходного текста."""

    return " ".join(text.split())


def _has_class(element: _Element, class_name: str) -> bool:
    """Проверить целое имя CSS-класса элемента."""

    return class_name in element.attributes.get("class", "").split()


def _descendants(element: _Element) -> list[_Element]:
    """Получить дочерние элементы без содержимого скрытых контейнеров."""

    result: list[_Element] = []
    pending = list(reversed(element.children))

    while pending:
        child = pending.pop()

        if isinstance(child, _Element) and not _is_hidden(child.tag, child.attributes):
            result.append(child)
            pending.extend(reversed(child.children))

    return result


def _metadata(parser: _PageParser, name: str) -> list[str]:
    """Прочитать непустые значения указанного метаполя без повторов."""

    values = [
        _compact(element.attributes.get("content", ""))
        for element in parser.elements
        if element.tag == "meta" and element.attributes.get("name", "").lower() == name
    ]

    return list(dict.fromkeys(value for value in values if value))


def _article_scope(parser: _PageParser) -> _Element:
    """Найти единственную область научной публикации, а не меню или литературу."""

    articles = [
        element for element in parser.elements
        if element.attributes.get("itemtype") in {
            "http://schema.org/ScholarlyArticle", "https://schema.org/ScholarlyArticle",
        }
    ]

    if len(articles) != 1:
        raise ValueError("В карточке УФН не найдена единственная область научной статьи")

    return articles[0]


def _itemprop_text(elements: list[_Element], name: str) -> str:
    """Прочитать первое непустое поле микроразметки текущей статьи."""

    for element in elements:
        if name in element.attributes.get("itemprop", "").split():
            text = _compact(element.text())

            if text:
                return text

    return ""


def _labeled_field(elements: list[_Element], label: str) -> list[_Element | str]:
    """Прочитать содержимое подписанного поля до переноса или следующей подписи."""

    for element in elements:
        if not _has_class(element, "p"):
            continue

        after_label = False
        nodes: list[_Element | str] = []

        for child in element.children:
            if after_label:
                if isinstance(child, _Element) and (
                    child.tag == "br" or _has_class(child, "gray")
                ):
                    break

                nodes.append(child)
                continue

            after_label = (
                isinstance(child, _Element) and _has_class(child, "gray") and
                _compact(child.text()) == label
            )

        if after_label:
            return nodes

    return []


def _article_doi(elements: list[_Element]) -> str | None:
    """Извлечь DOI из подписанного русского блока, исключив English citation."""

    text = _compact("".join(
        child.text() if isinstance(child, _Element) else child
        for child in _labeled_field(elements, "DOI:")
    ))

    return text if re.fullmatch(r"10\.[0-9]{4,9}/\S+", text) else None


def _article_pacs(elements: list[_Element], *, legacy_links: bool = False) -> list[str]:
    """Прочитать коды из всей видимой строки PACS, включая текст между ссылками."""

    nodes = _labeled_field(elements, "PACS:")
    linked = [
        _compact(child.text()) for child in nodes
        if isinstance(child, _Element) and child.tag == "a" and re.fullmatch(
            r"/ru/pacs/[0-9]{2}\.[0-9]{2}\.[A-Za-z+\-]{1,2}/",
            child.attributes.get("href", ""),
        )
    ]

    if legacy_links:
        return list(dict.fromkeys(code for code in linked if code))

    text = _compact("".join(
        child.text() if isinstance(child, _Element) else child for child in nodes
    ))

    # УФН иногда опускает точку перед суффиксом или публикует одну букву.
    # Для проверки сохраняем написание издателя, не восстанавливая пропущенные знаки.
    # В выпуске 2009/4 два кода разделены точкой и пробелом вместо запятой.
    values = re.split(r"\s*[,;]\s*|\.\s+(?=[0-9]{2}\.[0-9]{2})", text.removesuffix("(все)").rstrip())

    # Неизвестная подпись ссылки нужна регистратору, чтобы отложить всё поле.
    return list(dict.fromkeys(
        value for value in values if value and (value in linked or PACS_CODE.fullmatch(value))
    ))


def _article_authors(parser: _PageParser, elements: list[_Element]) -> list[str]:
    """Прочитать авторов из citation_author или микроразметки, исключив аффилиации."""

    authors = _metadata(parser, "citation_author")

    if not authors:
        authors = [
            _compact(element.text(exclude_superscripts=True)) for element in elements
            if element.attributes.get("itemprop") == "author"
        ]

    return list(dict.fromkeys(author for author in authors if author))


def _article_section(parser: _PageParser) -> str | None:
    """Прочитать явную рубрику над карточкой, не выводя её из названия статьи."""

    sections = [
        _compact(element.text()) for element in parser.elements
        if element.tag == "a" and re.fullmatch(
            r"/ru/rubrics/[a-z-]+/", element.attributes.get("href", "")
        )
    ]
    sections = list(dict.fromkeys(section for section in sections if section))

    return sections[0] if len(sections) == 1 else None


def _article_pdf_references(parser: _PageParser, elements: list[_Element]) -> list[str]:
    """Прочитать метаполе и видимые кнопки полного текста текущей карточки."""

    references = _metadata(parser, "citation_pdf_url")

    for element in elements:
        if _has_class(element, "fulltext"):
            references.extend(
                child.attributes.get("href", "") for child in _descendants(element)
                if child.tag == "a" and _has_class(child, "pdf")
            )

    return references


def _matching_pdf_urls(
    references: list[str], page_url: str, *, legacy_pdf_links: bool = False,
    allow_oral_agenda: bool = False,
) -> set[str]:
    """Отобрать опубликованные русские PDF того же года и выпуска."""

    article = ARTICLE_PATH.fullmatch(urlsplit(page_url).path)

    if article is None:
        raise ValueError("Ожидается адрес карточки статьи УФН")

    urls: set[str] = set()
    year, issue = article.group(1), article.group(2)
    path_pattern = LEGACY_PDF_PATH if legacy_pdf_links else PDF_PATH
    directory_years = {year} if legacy_pdf_links else {year, year[2:]}
    filename_year = year[2:] if legacy_pdf_links else rf"(?:{year}|{year[2:]})"
    filename_suffix = "" if legacy_pdf_links else r"(?:_min)?"

    for reference in references:
        url = _resolve_link(reference, page_url)

        if url is None:
            continue

        agenda = ORAL_AGENDA_PATH.fullmatch(urlsplit(url).path) if allow_oral_agenda else None

        if agenda is not None and agenda.group("year") == year[2:] and agenda.group("issue") == issue:
            urls.add(url)
            continue

        matched = path_pattern.fullmatch(urlsplit(url).path)

        if (
            matched is not None and matched.group("year") in directory_years and
            matched.group("issue") == issue and
            re.fullmatch(rf"r{filename_year}{issue}[a-z]{filename_suffix}", matched.group("filename")) is not None
        ):
            # Буква карточки и файла может различаться: /a/ июня 2026 года
            # явно ссылается на r266z.pdf. Адрес из буквы карточки не выводим.
            # Суффикс _min также опубликован явно в устном выпуске 2009/6/a;
            # его не добавляем и не удаляем при выборе ссылки.
            urls.add(url)

    return urls


def _compilation_pdf_entries(
    fulltext: _Element, page_url: str, *, allow_oral_agenda: bool = False,
) -> list[dict[str, str]] | None:
    """Распознать прямые строки «подпись — PDF — размер» сводной карточки."""

    rows: list[list[_Element]] = [[]]

    for child in fulltext.children:
        if isinstance(child, str):
            if child.strip():
                return

            continue

        if _is_hidden(child.tag, child.attributes):
            continue

        if child.tag == "br":
            if rows[-1]:
                rows.append([])

        else:
            rows[-1].append(child)

    entries: list[dict[str, str]] = []

    for row in rows:
        if not row:
            continue

        if len(row) not in {2, 3}:
            return

        description, link = row[:2]

        if (
            description.tag != "span" or not _has_class(description, "fulltext-desc") or
            link.tag != "a" or not _has_class(link, "pdf") or
            (len(row) == 3 and (row[2].tag != "span" or not _has_class(row[2], "fulltext-size")))
        ):
            return

        label = _compact(description.text())
        urls = _matching_pdf_urls(
            [link.attributes.get("href", "")], page_url, allow_oral_agenda=allow_oral_agenda,
        )

        if not label or len(urls) != 1:
            return

        entries.append({"label": label, "url": next(iter(urls))})

    buttons = [element for element in _descendants(fulltext) if element.tag == "a" and _has_class(element, "pdf")]

    if (
        len(entries) < 2 or len(buttons) != len(entries) or
        len({entry["url"] for entry in entries}) != len(entries)
    ):
        return

    return entries


def _visible_children(element: _Element) -> list[_Element]:
    """Прочитать непосредственные видимые элементы без служебных скрытых блоков."""

    return [
        child for child in element.children
        if isinstance(child, _Element) and not _is_hidden(child.tag, child.attributes)
    ]


def _has_session_reports(article_scope: _Element, pdf_count: int) -> bool:
    """Проверить программу сессии, когда все файлы подписаны одинаково."""

    abstracts = [
        child for child in _visible_children(article_scope)
        if child.attributes.get("itemprop") == "articleBody"
    ]

    if len(abstracts) != 1:
        return False

    abstract = abstracts[0]
    lists = _visible_children(abstract)

    if len(lists) != 1 or lists[0].tag != "ol":
        return False

    reports = _visible_children(lists[0])
    report_texts = {_compact(report.text()) for report in reports if report.tag == "li"}
    position = abstract.children.index(lists[0])
    introduction = _compact("".join(child for child in abstract.children[:position] if isinstance(child, str)))
    conclusion = _compact("".join(child for child in abstract.children[position + 1:] if isinstance(child, str)))

    return (
        introduction.endswith("На сессии были заслушаны доклады:") and
        conclusion == "Краткое содержание докладов публикуется ниже." and
        len(reports) == len(report_texts) == pdf_count and "" not in report_texts
    )


def _has_navigation_rubric(
    parser: _PageParser, article_scope: _Element, page_url: str, rubric: str, *, href: str | None = None,
) -> bool:
    """Проверить текстовую рубрику в навигационной таблице перед текущей статьёй."""

    parents = [
        element for element in [parser.root, *parser.elements]
        if any(child is article_scope for child in element.children)
    ]

    if len(parents) != 1:
        return False

    preceding: list[_Element] = []
    trailing_text = False

    for child in parents[0].children:
        if child is article_scope:
            break

        if isinstance(child, str) and child.strip():
            trailing_text = True

        if isinstance(child, _Element) and not _is_hidden(child.tag, child.attributes) and child.tag != "br":
            preceding.append(child)
            trailing_text = False

    if trailing_text or not preceding or preceding[-1].tag != "table":
        return False

    issue_url = page_url.rsplit("/", 2)[0] + "/"
    navigation_tables = [
        element for element in preceding if element.tag == "table" and any(
            child.tag == "a" and _resolve_link(child.attributes.get("href", ""), page_url) == issue_url
            for child in _descendants(element)
        )
    ]

    if len(navigation_tables) != 1 or navigation_tables[0] is not preceding[-1]:
        return False

    rows = _visible_children(navigation_tables[0])

    if len(rows) != 2 or any(row.tag != "tr" for row in rows):
        return False

    navigation_cells = _visible_children(rows[0])

    if not navigation_cells or navigation_cells[0].tag != "td" or not any(
        element.tag == "a" and _resolve_link(element.attributes.get("href", ""), page_url) == issue_url
        for element in _descendants(navigation_cells[0])
    ):
        return False

    cells = _visible_children(rows[1])

    if len(cells) != 1 or cells[0].tag != "td" or not _has_class(cells[0], "no_print"):
        return False

    labels = _visible_children(cells[0])

    if len(labels) != 1 or _compact(labels[0].text()) != rubric or _compact(cells[0].text()) != rubric:
        return False

    if href is not None:
        return labels[0].tag == "a" and labels[0].attributes.get("href") == href

    return labels[0].tag == "span"


def _issue_compilation_pdfs(
    parser: _PageParser, article_scope: _Element, page_url: str,
    *, defer_unknown_selection: bool,
) -> tuple[str, list[dict[str, str]]] | None:
    """Проверить подписанные ссылки и определить, подтверждён ли характер подборки."""

    rubrics = {
        element.attributes.get("href", "") for element in parser.elements
        if element.tag == "a" and re.fullmatch(r"/ru/rubrics/[a-z-]+/", element.attributes.get("href", ""))
    }

    nobel_compilation = not rubrics and _has_navigation_rubric(parser, article_scope, page_url, NOBEL_SECTION)
    oral_compilation = not rubrics and _has_navigation_rubric(parser, article_scope, page_url, ORAL_SECTION)
    conference_compilation = rubrics == {CONFERENCE_RUBRIC_PATH} and _has_navigation_rubric(
        parser, article_scope, page_url, "Конференции и симпозиумы", href=CONFERENCE_RUBRIC_PATH,
    )

    known_compilation = (
        rubrics == {"/ru/rubrics/special-issue/"} or nobel_compilation or oral_compilation or conference_compilation
    )

    if not known_compilation and not defer_unknown_selection:
        return

    forms = [
        child for child in article_scope.children
        if isinstance(child, _Element) and child.tag == "form" and
        child.attributes.get("name") == "fulltext-form" and not _is_hidden(child.tag, child.attributes)
    ]

    if len(forms) != 1:
        return

    # Соседний блок English DOI не содержит PDF и не является перечнем материалов.
    fulltexts = [
        element for element in _descendants(forms[0]) if _has_class(element, "fulltext") and any(
            child.tag == "a" and _has_class(child, "pdf") for child in _descendants(element)
        )
    ]

    if len(fulltexts) != 1:
        return

    entries = _compilation_pdf_entries(fulltexts[0], page_url, allow_oral_agenda=oral_compilation)

    if entries is None:
        return

    labels = [entry["label"] for entry in entries]
    distinct_labels = set(labels)
    generic_session_labels = distinct_labels == {"Текст"}

    if len(distinct_labels) != len(labels):
        if not (conference_compilation and generic_session_labels and _has_session_reports(article_scope, len(entries))):
            return

    elif conference_compilation:
        reports = entries[1:] if entries[0]["label"] == "Вступительное слово" else entries
        known_compilation = all(re.fullmatch(r"Доклад [1-9][0-9]*", entry["label"]) for entry in reports)

    if not known_compilation and not defer_unknown_selection:
        return

    if nobel_compilation:
        if labels.count("Пресс-релиз") != 1 or any(
            not label.startswith("Нобелевская лекция ") or not label.removeprefix("Нобелевская лекция ").strip()
            for label in labels if label != "Пресс-релиз"
        ):
            return

    if oral_compilation:
        named_reports = labels.count(ORAL_MINIMUM_LABEL) == 1
        agenda_label = ORAL_MINIMUM_LABEL if named_reports else "Повестка"
        report_pattern = r"Доклад [А-ЯЁ]\.[А-ЯЁ]\. [А-ЯЁ][а-яё]+" if named_reports else r"Доклад [1-9][0-9]*"

        # В опубликованном перечне отсутствует «Доклад 5»: сохраняем порядок
        # и исходные номера, не дополняя список предположениями.
        if labels.count(agenda_label) != 1 or any(
            re.fullmatch(report_pattern, label) is None for label in labels if label != agenda_label
        ):
            return

        for entry in entries:
            # В выпуске 2007/4 именные доклады отделены от явно подписанной
            # повестки с «Физическим минимумом»; её URL не относится к докладу.
            if named_reports and entry["label"] == agenda_label:
                if ORAL_AGENDA_PATH.fullmatch(urlsplit(entry["url"]).path) is None:
                    return

            elif not _matching_pdf_urls([entry["url"]], page_url):
                return

    urls = {entry["url"] for entry in entries}
    metadata_urls = {_resolve_link(reference, page_url) for reference in _metadata(parser, "citation_pdf_url")}
    references = _article_pdf_references(parser, _descendants(article_scope))
    all_urls = _matching_pdf_urls(references, page_url, allow_oral_agenda=oral_compilation)

    # Метаполе не выбирает один компонент за всю подборку. При этом чужая
    # ссылка или дополнительный конфликтующий блок не должны быть скрыты.
    if len(metadata_urls) > 1 or not metadata_urls.issubset(urls) or all_urls != urls:
        return

    if generic_session_labels or not known_compilation:
        # У одинаково подписанных и нераспознанных кнопок сверяем все адреса,
        # в том числе те, которые фильтр не отнёс к PDF этого выпуска.
        if {_resolve_link(reference, page_url) for reference in references} != urls:
            return

    if known_compilation:
        return "deferred_multiple_materials", entries

    return "deferred_ambiguous_pdfs", entries


def _article_pdf(
    parser: _PageParser,
    elements: list[_Element],
    page_url: str,
    *,
    legacy_pdf_links: bool = False,
) -> str | None:
    """Выбрать явный PDF текущей статьи, не подставляя адрес отсутствующего файла."""

    references = _article_pdf_references(parser, elements)
    urls = _matching_pdf_urls(references, page_url, legacy_pdf_links=legacy_pdf_links)

    if len(urls) > 1:
        raise ValueError("В карточке УФН указаны разные русские PDF текущей статьи")

    if any(references) and not urls and not legacy_pdf_links:
        LOGGER.warning(
            "УФН: опубликованные ссылки на PDF не соответствуют проверенному формату "
            "текущей русской статьи; файл не скачивается: %s", page_url,
        )

    return next(iter(urls)) if urls else None


def _article_requires_subscription(article_scope: _Element) -> bool:
    """Распознать отключённый PDF и пояснение только в текущей форме полного текста."""

    # Подтверждённая форма является непосредственным дочерним узлом статьи.
    # Вложенные цитаты, рекомендации и сведения о других материалах не учитываем.
    forms = [
        element for element in article_scope.children
        if isinstance(element, _Element) and element.tag == "form" and
        element.attributes.get("name") == "fulltext-form" and
        not _is_hidden(element.tag, element.attributes)
    ]

    if len(forms) != 1:
        return False

    form_elements = _descendants(forms[0])

    # Одна надпись или устаревшая отключённая кнопка не отменяют действующую
    # ссылку. Распознаём только подтверждённое сочетание в форме текущей статьи.
    if any(
        element.tag == "a" and _has_class(element, "pdf") and element.attributes.get("href", "").strip()
        for element in form_elements
    ):
        return False

    for element in form_elements:
        if not _has_class(element, "fulltext") or SUBSCRIPTION_NOTICE not in _compact(element.text()):
            continue

        if any(
            child.tag == "a" and _has_class(child, "file-link") and
            _has_class(child, "pdf") and _has_class(child, "disabled-link") and
            "href" not in child.attributes
            for child in _descendants(element)
        ):
            return True

    return False


def _metadata_language(title: str, abstract: str) -> str:
    """Не считать русский путь достаточным доказательством языка текста карточки."""

    title_cyrillic = len(re.findall(r"[А-Яа-яЁё]", title))
    title_latin = len(re.findall(r"[A-Za-z]", title))
    abstract_cyrillic = len(re.findall(r"[А-Яа-яЁё]", abstract))
    abstract_latin = len(re.findall(r"[A-Za-z]", abstract))

    if title_cyrillic >= 3 and title_cyrillic > title_latin and (
        not abstract or abstract_cyrillic > abstract_latin
    ):
        return "ru"

    if title_latin >= 3 and not title_cyrillic and not abstract_cyrillic:
        return "en"

    return "und"


def parse_article(
    html: str, page_url: str, *, legacy_pdf_links: bool = False, legacy_pacs_links: bool = False,
    defer_unknown_selection: bool = False,
) -> Document:
    """
    Извлечь метаданные статьи и опубликованный русский PDF без скачивания.

    legacy_pdf_links воспроизводит прежний отбор ссылок только для проверки
    сохранённых карточек: каталог с полным годом и имя файла с коротким годом.
    legacy_pacs_links аналогично воспроизводит прежнее чтение PACS только из ссылок.
    Новый сбор использует также короткие каталоги и полные годы в именах,
    подтверждённые исходными страницами архива.
    Сборщик может отложить проверенный перечень ссылок с неизвестным назначением
    для ручного просмотра, сохранив метаданные карточки и подписи издателя.
    """

    if classify_url(page_url) != "article":
        raise ValueError("Ожидается адрес русской карточки статьи УФН")

    parser = _parse_html(html)
    article_scope = _article_scope(parser)
    elements = _descendants(article_scope)
    titles = _metadata(parser, "citation_title")
    title = _itemprop_text(elements, "headline") or (titles[0] if len(titles) == 1 else "")

    if not title:
        raise ValueError("В карточке УФН не найдено название статьи")

    # На сайте articleBody обозначает аннотацию; полный текст доступен отдельно в PDF.
    abstract = _itemprop_text(elements, "articleBody")
    language = _metadata_language(title, abstract)
    year, issue, _ = urlsplit(page_url).path.strip("/").split("/")[2:]
    document = Document(
        source=SOURCE_ID,
        url=page_url,
        title=title,
        text=abstract,
        authors=_article_authors(parser, elements),
        section=_article_section(parser),
        language=language,
        extra={
            "journal": JOURNAL_NAME,
            "year": int(year),
            "issue": issue,
            "content_role": "metadata_only",
            "text_source": "abstract",
            "language_basis": "title_and_abstract_heuristic",
        },
    )

    volumes = _metadata(parser, "citation_volume")

    if len(volumes) == 1 and volumes[0].isdigit():
        document.extra["volume"] = volumes[0]

    doi = _article_doi(elements)

    if doi is not None:
        document.extra["doi"] = doi

    pacs = _article_pacs(elements, legacy_links=legacy_pacs_links)

    if pacs:
        document.extra["pacs_codes_raw"] = pacs

    keywords = _compact("".join(
        child.text() if isinstance(child, _Element) else child
        for child in _labeled_field(elements, "Ключевые слова:")
    ))

    if keywords:
        document.extra["keywords"] = [
            keyword.strip() for keyword in keywords.split(",") if keyword.strip()
        ]

    if language == "ru":
        if _article_requires_subscription(article_scope):
            document.extra["pdf_access_status"] = "subscription_required"
            document.extra["pdf_access_reason"] = SUBSCRIPTION_NOTICE
            LOGGER.warning(
                "УФН: %s; кнопка PDF отключена, ссылка citation_pdf_url не запрашивается: %s",
                SUBSCRIPTION_NOTICE, page_url,
            )

        else:
            selection = None if legacy_pdf_links else _issue_compilation_pdfs(
                parser, article_scope, page_url, defer_unknown_selection=defer_unknown_selection,
            )

            if selection is not None:
                status, candidates = selection
                document.extra.update(pdf_selection_status=status, pdf_candidates=candidates)

                if status == "deferred_multiple_materials":
                    document.extra["publication_kind"] = "issue_compilation"

                    if all(entry["label"] == "Текст" for entry in candidates):
                        # В программе сессии DOI указан один на несколько докладов.
                        # Он остаётся в исходном HTML до сверки отдельных работ.
                        document.extra.pop("doi", None)

                if document.section is None:
                    for section in (NOBEL_SECTION, ORAL_SECTION):
                        if _has_navigation_rubric(parser, article_scope, page_url, section):
                            document.section = section
                            break

                LOGGER.warning(
                    "УФН: сохранены подписи и ссылки на %s PDF; единый PDF не назначен: %s", len(candidates), page_url,
                )

            else:
                document.pdf_url = _article_pdf(parser, elements, page_url, legacy_pdf_links=legacy_pdf_links)

    else:
        document.extra["skipped_non_russian"] = True

    return document
