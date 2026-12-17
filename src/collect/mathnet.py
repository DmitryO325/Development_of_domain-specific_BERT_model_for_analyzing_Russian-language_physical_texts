"""Разбор опубликованных ссылок и карточек Math-Net без обращения к API."""

from __future__ import annotations

import re
import sys

from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import parse_qsl, urljoin, urlsplit

from .base import Document, HttpResponseSnapshot
from .jetp_letters import _compact, _descendants, _parse_html
from .journal_sources import JournalSource

SOURCE_ID = "mathnet"
START_URL = "https://www.mathnet.ru/"
ALLOWED_ORIGINS = ("https://www.mathnet.ru",)
DEFAULT_ENCODING = "windows-1251"
JOURNAL_ID = re.compile(r"[a-z]+")
SHORT_PATH = re.compile(r"/rus/([a-z]+)([1-9][0-9]*)?")
PDF_PATH = re.compile(r"/links/[0-9a-f]{32}/([a-z]+)([1-9][0-9]*)\.pdf")


def _parameters(url: str) -> dict[str, str] | None:
    """Отвергнуть неоднозначные адреса до разбора параметров публичной страницы."""

    if not isinstance(url, str) or not url or any(
        character.isspace() or ord(character) < 32 or ord(character) == 127
        for character in url
    ) or any(character in url for character in "#\\%"):
        return

    parsed = urlsplit(url)

    if f"{parsed.scheme}://{parsed.netloc}" not in ALLOWED_ORIGINS:
        return

    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    parameters = dict(pairs)

    if len(parameters) != len(pairs) or any(not value for value in parameters.values()):
        return

    return parameters


def classify_url(url: str) -> str | None:
    """Узнавать только подтверждённые русские страницы и ссылки полного текста."""

    parameters = _parameters(url)

    if parameters is None:
        return

    path = urlsplit(url).path

    if path == "/" and not parameters:
        return "archive"

    short = SHORT_PATH.fullmatch(path)

    if short is not None and not parameters:
        return "article" if short.group(2) else "archive"

    if PDF_PATH.fullmatch(path) and not parameters:
        return "pdf"

    if not JOURNAL_ID.fullmatch(parameters.get("jrnid", "")) or parameters.get("option_lang") != "rus":
        return

    if path == "/php/journal.phtml" and set(parameters) == {"jrnid", "option_lang"}:
        return "archive"

    if path == "/php/archive.phtml":
        common = {"jrnid", "option_lang", "wshow"}

        if parameters.get("wshow") == "contents" and set(parameters) == common:
            return "archive"

        if (
            parameters.get("wshow") == "issue" and set(parameters) == common | {"year", "volume", "issue"} and
            re.fullmatch(r"[12][0-9]{3}", parameters["year"]) and all(
                re.fullmatch(r"[1-9][0-9]*", parameters[key]) for key in ("volume", "issue")
            )
        ):
            return "issue"

        if (
            parameters.get("wshow") == "paper" and set(parameters) == common | {"paperid"} and
            re.fullmatch(r"[1-9][0-9]*", parameters["paperid"])
        ):
            return "article"

    if (
        path == "/php/getFT.phtml" and set(parameters) == {"jrnid", "paperid", "what", "option_lang"} and
        parameters.get("what") == "fullt" and re.fullmatch(r"[1-9][0-9]*", parameters["paperid"])
    ):
        return "pdf"


def journal_id_for(url: str) -> str | None:
    """Прочитать журнал из уже распознанной ссылки без угадывания идентификаторов."""

    if classify_url(url) is None:
        return

    short = SHORT_PATH.fullmatch(urlsplit(url).path) or PDF_PATH.fullmatch(urlsplit(url).path)

    return short.group(1) if short else dict(parse_qsl(urlsplit(url).query)).get("jrnid")


def _paper_id(url: str) -> str | None:
    """Прочитать номер статьи для проверки связанного PDF и перенаправления."""

    short = SHORT_PATH.fullmatch(urlsplit(url).path) or PDF_PATH.fullmatch(urlsplit(url).path)

    return short.group(2) if short else dict(parse_qsl(urlsplit(url).query)).get("paperid")


def article_identity(url: str) -> tuple[str, str]:
    """Объединить опубликованные короткие и длинные адреса одной карточки."""

    journal_id = journal_id_for(url)
    paper_id = _paper_id(url)

    if classify_url(url) != "article" or journal_id is None or paper_id is None:
        raise ValueError("Для идентификации нужна публичная карточка Math-Net")

    return journal_id, paper_id


def _resolve_link(reference: str, page_url: str) -> str | None:
    """Разрешить явный href без служебных путей, фрагментов и относительного обхода."""

    if not reference or any(character in reference for character in "#\\%") or any(
        character.isspace() or ord(character) < 32 for character in reference
    ) or any(part in {".", ".."} for part in urlsplit(reference).path.split("/")):
        return

    target = urljoin(page_url, reference)

    return target if classify_url(target) is not None else None


def extract_links(html: str, page_url: str) -> list[str]:
    """Собрать только опубликованные ссылки из старой табличной разметки сайта."""

    if classify_url(page_url) not in {"archive", "issue", "article"}:
        raise ValueError("Неизвестная публичная HTML-страница Math-Net")

    # Уже используемый разборщик старого HTML сохраняет текст и формулы из alt.
    parser = _parse_html(html)
    links: list[str] = []

    for element in parser.elements:
        if element.tag != "a":
            continue

        target = _resolve_link(element.attributes.get("href", ""), page_url)

        if target is not None and target not in links:
            links.append(target)

    return links


def accepted_statuses(url: str) -> frozenset[int]:
    """Принять короткую опубликованную ссылку, сохранив её явное перенаправление."""

    if SHORT_PATH.fullmatch(urlsplit(url).path) or urlsplit(url).path == "/php/getFT.phtml":
        return frozenset({200, 301, 302})

    return frozenset({200})


def resolve_redirect(snapshot: HttpResponseSnapshot) -> str | None:
    """Проверить однократный переход короткой ссылки к той же статье или журналу."""

    short = SHORT_PATH.fullmatch(urlsplit(snapshot.requested_url).path)
    is_pdf = urlsplit(snapshot.requested_url).path == "/php/getFT.phtml"

    if (short is None and not is_pdf) or snapshot.status_code not in {301, 302}:
        return

    locations = [value for name, value in snapshot.headers if name == "location"]

    if len(locations) != 1:
        raise ValueError("Math-Net вернул неоднозначное перенаправление")

    target = _resolve_link(locations[0], snapshot.requested_url)

    if (
        target is None or urlsplit(target).path.startswith("/rus/") or
        classify_url(target) != classify_url(snapshot.requested_url) or
        journal_id_for(target) != journal_id_for(snapshot.requested_url) or
        _paper_id(target) != _paper_id(snapshot.requested_url) or
        (is_pdf and PDF_PATH.fullmatch(urlsplit(target).path) is None)
    ):
        raise ValueError("Перенаправление Math-Net меняет журнал, статью или тип страницы")

    return target


def deferred_access_notice(snapshot: HttpResponseSnapshot) -> dict[str, str | int] | None:
    """Прочитать только подтверждённое уведомление об эмбарго, не разрешая переход к нему."""

    if (
        snapshot.status_code != 302 or snapshot.final_url != snapshot.requested_url or
        classify_url(snapshot.requested_url) != "pdf" or
        urlsplit(snapshot.requested_url).path != "/php/getFT.phtml"
    ):
        return

    locations = [value for name, value in snapshot.headers if name.lower() == "location"]

    if len(locations) != 1:
        raise ValueError("Math-Net вернул неоднозначное уведомление о доступе")

    location = locations[0]

    if not location or len(location) > 8192 or any(
        character.isspace() or ord(character) < 32 or ord(character) == 127
        for character in location
    ) or any(character in location for character in "#\\"):
        raise ValueError("Некорректный адрес уведомления Math-Net")

    target = urljoin(snapshot.requested_url, location)
    parsed = urlsplit(target)

    if parsed.path != "/php/infoFT.phtml":
        return

    if (
        f"{parsed.scheme}://{parsed.netloc}" not in ALLOWED_ORIGINS or
        urlsplit(location).path not in {"infoFT.phtml", "/php/infoFT.phtml"}
    ):
        raise ValueError("Уведомление Math-Net меняет источник или путь")

    if re.search(r"%(?![0-9A-Fa-f]{2})", parsed.query):
        raise ValueError("Неверное кодирование параметров уведомления Math-Net")

    try:
        # Служебное описание в наблюдаемом ответе кодируется в Windows-1251.
        # Этот разбор не расширяет список разрешённых для скачивания адресов.
        pairs = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True,
                          encoding="cp1251", errors="strict", max_num_fields=8)

    except (UnicodeDecodeError, ValueError) as exception:
        raise ValueError("Некорректные параметры уведомления Math-Net") from exception

    parameters = dict(pairs)
    required = {"what", "access_type", "opendate", "jrnid", "paperid", "option_lang",
                "access_description", "qsrw"}

    if len(parameters) != len(pairs) or set(parameters) != required or any(
        not value or any(ord(character) < 32 or ord(character) == 127 for character in value)
        for value in parameters.values()
    ):
        raise ValueError("Неоднозначные или неизвестные поля уведомления Math-Net")

    for item in parsed.query.split("&"):
        name, _, value = item.partition("=")

        if name not in required or (name not in {"access_description", "qsrw"} and parameters[name] != value):
            raise ValueError("Идентификаторы уведомления Math-Net должны быть явными")

    if (
        parameters["access_type"] != "FREELATER" or parameters["what"] != "fullt" or
        parameters["option_lang"] != "rus" or
        parameters["jrnid"] != journal_id_for(snapshot.requested_url) or
        parameters["paperid"] != _paper_id(snapshot.requested_url) or
        re.fullmatch(r"[1-9][0-9]{0,11}", parameters["opendate"]) is None
    ):
        raise ValueError("Уведомление Math-Net не подтверждает эмбарго той же статьи")

    timestamp = int(parameters["opendate"])

    try:
        open_at = datetime.fromtimestamp(timestamp, tz=UTC).isoformat()

    except (ValueError, OverflowError, OSError) as exception:
        raise ValueError("Дата открытия Math-Net выходит за допустимый диапазон") from exception

    # Непрозрачный qsrw остаётся только в исходном HTTP-свидетельстве.
    return {
        "access_type": parameters["access_type"], "open_at": open_at, "open_timestamp": timestamp,
        "access_description": parameters["access_description"],
        "journal_id": parameters["jrnid"], "paper_id": parameters["paperid"],
    }


def resolve_article_redirect(snapshot: HttpResponseSnapshot) -> str | None:
    """Предоставить общему сборщику проверенное перенаправление карточки."""

    return resolve_redirect(snapshot)


def _amsbib_fields(text: str) -> dict[str, str]:
    """Прочитать оригинал AMSBIB отдельно от перевода и его собственного DOI."""

    original = text.split(r"\transl", 1)[0]
    # В tmf11179 ссылка ADS идёт после DOI; это отдельное поле, а не продолжение crossref.
    command = r"\\(RBibitem|by|paper|jour|yr|vol|issue|pages|mathnet|crossref|adsnasa|mathscinet|zmath|elib|isi)\b"
    matches = list(re.finditer(command, original))
    fields: dict[str, str] = {}

    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(original)
        value = original[match.end():end].strip()

        if value.startswith("{") and value.endswith("}"):
            value = value[1:-1]

        key = match.group(1)

        if key in fields and fields[key] != value:
            raise ValueError(f"В AMSBIB Math-Net повторяется поле {key}")

        fields[key] = value

    return fields


def parse_article(html: str, page_url: str) -> Document:
    """Извлечь оригинальную библиографию, аннотацию и явно связанный полный PDF."""

    if classify_url(page_url) != "article":
        raise ValueError("Для разбора нужна публичная карточка статьи Math-Net")

    parser = _parse_html(html)
    citations = [element for element in parser.elements if "showamsbib" in element.attributes.get("class", "").split()]

    if len(citations) != 1:
        raise ValueError("Карточка Math-Net не содержит единственный блок AMSBIB")

    fields = _amsbib_fields(citations[0].text())
    title = _compact(fields.get("paper", ""))
    journal_id = journal_id_for(page_url)
    paper_id = _paper_id(page_url)
    mathnet_id = f"{journal_id}{paper_id}"

    if not title or not re.fullmatch(r"[12][0-9]{3}", fields.get("yr", "")):
        raise ValueError("В карточке Math-Net отсутствует название или год оригинальной статьи")

    if fields.get("mathnet", "").rstrip("/").rsplit("/", 1)[-1] != mathnet_id:
        raise ValueError("Идентификатор AMSBIB не соответствует адресу карточки")

    sections: dict[str, str] = {}

    for element in parser.elements:
        if element.tag != "div" or "around-button" not in element.attributes.get("class", "").split():
            continue

        labels = [child for child in _descendants(element) if child.tag == "b"]

        if not labels:
            continue

        label = _compact(labels[0].text())
        text = _compact(element.text())

        if text.startswith(label):
            sections[label.rstrip(":")] = text[len(label):].strip()

    pdf_urls = [url for url in extract_links(html, page_url) if classify_url(url) == "pdf"]

    if any(journal_id_for(url) != journal_id or _paper_id(url) != paper_id for url in pdf_urls):
        raise ValueError("Ссылка полного текста Math-Net относится к другой статье")

    if len(pdf_urls) > 1:
        raise ValueError("Карточка Math-Net содержит несколько разных ссылок полного текста")

    doi_reference = fields.get("crossref", "")
    doi = doi_reference.removeprefix("https://doi.org/").removeprefix("http://doi.org/")

    if doi and re.fullmatch(r"10\.[0-9]{4,9}/\S+", doi) is None:
        raise ValueError("В AMSBIB Math-Net некорректный DOI оригинальной статьи")

    language_label = sections.get("Язык публикации", "").lower()
    language = "ru" if re.search(r"[А-Яа-яЁё]", title) else "und"

    if language_label:
        language = {"русский": "ru", "английский": "en"}.get(language_label, "und")

    return Document(
        source="mathnet.ru", url=page_url, title=title,
        text=sections.get("Аннотация", ""),
        authors=[_compact(author.replace("~", " ")) for author in fields.get("by", "").split(",") if author.strip()],
        published=fields["yr"], pdf_url=pdf_urls[0] if pdf_urls else None, language=language,
        extra={
            "content_role": "metadata_only", "mathnet_id": mathnet_id,
            "journal_id": journal_id, "journal": fields.get("jour", ""), "doi": doi or None,
            "volume": fields.get("vol"), "issue": fields.get("issue"), "pages": fields.get("pages"),
            "keywords": sections.get("Ключевые слова", ""), "udc": sections.get("УДК", ""),
            "language_basis": "explicit_label" if language_label else "title_script_only",
            "full_text_language_verified": False,
        },
    )


@dataclass(frozen=True)
class MathnetSource(JournalSource):
    """Ограничить опубликованный граф одним явно выбранным журналом."""

    journal_id: str

    def validate_url(self, url: str) -> None:
        """Не разрешать ссылкам карточки расширять выбранный журнал или портал."""

        super().validate_url(url)
        journal_id = journal_id_for(url)

        if journal_id is not None and journal_id != self.journal_id:
            raise ValueError("Ссылка Math-Net относится к другому журналу")

    def extract_links(self, html: str, page_url: str) -> list[str]:
        """Оставить в очереди только выбранный журнал и не возвращаться в каталог."""

        return [url for url in extract_links(html, page_url) if journal_id_for(url) == self.journal_id]


def get_source(journal_id: str) -> MathnetSource:
    """Создать область обхода; наличие журнала затем подтверждается ссылкой каталога."""

    if not isinstance(journal_id, str) or JOURNAL_ID.fullmatch(journal_id) is None:
        raise ValueError("Код журнала Math-Net должен состоять из строчных латинских букв")

    return MathnetSource(sys.modules[__name__], journal_id)
