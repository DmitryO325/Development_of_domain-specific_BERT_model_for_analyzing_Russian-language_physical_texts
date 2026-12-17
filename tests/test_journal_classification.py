"""Проверки переноса PACS из журнальных карточек без потери происхождения."""

from __future__ import annotations

import copy
import hashlib
import tempfile
import unittest

from dataclasses import replace
from pathlib import Path

from src.collect.base import HttpResponseSnapshot
from src.collect.journal_sources import get_source
from src.corpus.journal_classification import article_pacs_signals
from src.corpus.journal_import import CollectedArticle
from src.corpus.journal_inventory_registration import reconcile_inventory_registration
from src.corpus.journal_registration import combine_article_plans, plan_collected_article
from src.corpus.manifests import ManifestPlan
from src.corpus.profiles import get_source_profile
from src.corpus.registration import reconcile_document_plan
from tests.test_jetp import ARTICLE_HTML as JETP_HTML, ARTICLE_URL as JETP_URL
from tests.test_journal_registration import JournalFixture, RETRIEVED_AT, RIGHTS_IDS
from tests.test_ufn_journal import ARTICLE_HTML as UFN_HTML, ARTICLE_URL as UFN_URL

REGISTERED_AT = "2026-10-13T13:00:00+00:00"
JETP_CODES = ["61.72.J−", "62.20.F-", "03.65.-w", "28.20.+v"]


def _jetp_html(value: str) -> str:
    """Добавить подписанное поле в сокращённую синтетическую карточку."""

    return JETP_HTML.replace(
        '<Font Class="pacs">DOI:',
        f'<Font Class="pacs">PACS: {value}</Font><br>\n<Font Class="pacs">DOI:',
    )


class JournalClassificationTests(unittest.TestCase):
    """Проверки исходных кодов, независимых HTML/PDF и повторной регистрации."""

    def setUp(self) -> None:
        """Подготовить изолированное хранилище с синтетическими правами и PDF."""

        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.fixture = JournalFixture(Path(temporary_directory.name))

    def _article(self, source: str, html: str | None = None) -> CollectedArticle:
        """Создать карточку из настоящего адаптера и тестового HTTP-свидетельства."""

        if source == "ufn":
            url = UFN_URL
            html = UFN_HTML if html is None else html

        else:
            url = JETP_URL
            html = _jetp_html(", ".join(JETP_CODES)) if html is None else html

        document = get_source(source).parse_article(html, url)
        card = HttpResponseSnapshot(
            url, url, 200, (("content-type", "text/html; charset=utf-8"),),
            RETRIEVED_AT, html.encode("utf-8"),
        )
        self.assertIsNotNone(document.pdf_url)
        pdf = replace(
            self.fixture.pdf, requested_url=str(document.pdf_url), final_url=str(document.pdf_url),
        )

        return CollectedArticle(
            document, get_source_profile(source), card, pdf, self.fixture.record_path,
        )

    def _plan(self, article: CollectedArticle) -> ManifestPlan:
        """Сформировать план с фиксированным временем и тестовыми правами."""

        return plan_collected_article(
            article, rights_record_ids=RIGHTS_IDS, registered_at=REGISTERED_AT,
        )

    def test_codes_keep_card_provenance_with_and_without_pdf(self) -> None:
        """PACS сохраняют исходные знаки и HTML-происхождение при позднем добавлении PDF."""

        for source, expected_codes in (
            ("ufn", ["04.20.−q", "04.70.Bw"]), ("jetp", JETP_CODES),
        ):
            with self.subTest(source=source):
                article = self._article(source)
                before = copy.deepcopy(article)
                metadata = self._plan(replace(article, pdf_response=None))
                full = self._plan(article)
                signals = full.works[0]["pacs_codes_raw"]

                self.assertEqual(metadata.works, full.works)
                self.assertEqual([signal["code"] for signal in signals], expected_codes)
                self.assertEqual(signals, [{
                    "code": code, "source_url": article.card_response.requested_url,
                    "retrieved_at": article.card_response.retrieved_at,
                    "evidence_sha256": hashlib.sha256(article.card_response.body).hexdigest(),
                } for code in expected_codes])
                self.assertEqual(len(full.works), 1)
                self.assertEqual({item["representation"] for item in full.artifacts}, {"html", "pdf"})
                self.assertEqual([item["representation"] for item in metadata.artifacts], ["html"])
                self.assertEqual(full.works[0]["udc_codes_raw"], [])
                self.assertNotIn("grnti_codes_raw", full.works[0])
                self.assertNotIn("mrnti_codes_raw", full.works[0])
                self.assertFalse(full.warnings)
                self.assertFalse(full.rights)
                self.assertEqual(article, before)

                for artifact in full.artifacts:
                    self.assertEqual(set(artifact["rights_record_ids"]), set(RIGHTS_IDS))

    def test_saved_jetp_json_still_reparses_without_new_extra_fields(self) -> None:
        """Старый формат JSON остаётся воспроизводимым, а PACS появляются только в плане."""

        article = self._article("jetp")
        self.fixture.archive.import_response(article.card_response)
        self.fixture.record["document"] = article.document.to_dict()
        self.fixture.record["card_response"] = self.fixture.archive.evidence_for(article.card_response)
        self.fixture.save_record()
        before = self.fixture.record_path.read_bytes()
        checked = self.fixture.article()
        plan = self._plan(checked)

        self.assertNotIn("pacs_codes_raw", checked.document.extra)
        self.assertEqual([signal["code"] for signal in plan.works[0]["pacs_codes_raw"]], JETP_CODES)
        self.assertEqual(self.fixture.record_path.read_bytes(), before)

    def test_jetp_ignores_doi_navigation_and_nested_references(self) -> None:
        """Одноимённый CSS-класс и PACS чужой публикации не становятся кодами статьи."""

        html = JETP_HTML.replace(
            "<body>", '<body><Font Class="pacs">PACS: 99.99.Xx</Font>',
        ).replace(
            "</P>",
            '<div class="references"><Font Class="pacs">PACS: 98.98.Yy</Font></div></P>',
        ).replace(
            "Выделены уровни.", "Выделены уровни. PACS: 97.97.Zz",
        )
        plan = self._plan(self._article("jetp", html))

        self.assertEqual(plan.works[0]["pacs_codes_raw"], [])
        self.assertEqual(plan.works[0]["doi"], "10.1234/test123")
        self.assertFalse(plan.warnings)

    def test_ufn_ignores_codes_outside_the_signed_article_field(self) -> None:
        """PACS навигации и литературы не добавляются к проверенному extra УФН."""

        html = UFN_HTML.replace(
            "</head><body>",
            '</head><body><div class="p"><span class="gray">PACS:</span>'
            '<a href="/ru/pacs/99.99.Xx/">99.99.Xx</a><br></div>',
        ).replace(
            'DOI: 10.9999/reference',
            'PACS: 98.98.Yy <a href="/ru/pacs/98.98.Yy/">98.98.Yy</a>',
        )
        signals, warnings = article_pacs_signals(self._article("ufn", html))

        self.assertEqual([signal["code"] for signal in signals], ["04.20.−q", "04.70.Bw"])
        self.assertFalse(warnings)

    def test_ambiguous_field_is_deferred_without_partial_codes(self) -> None:
        """Неподдержанное поле оставляет статью в плане и создаёт явное предупреждение."""

        for value in ("61.72.J-, 29.19.29", "", "61.72.J-, комментарий", "61.72.J-,"):
            with self.subTest(value=value):
                plan = self._plan(self._article("jetp", _jetp_html(value)))
                combined = combine_article_plans([plan])

                self.assertEqual(len(plan.works), 1)
                self.assertEqual(plan.works[0]["pacs_codes_raw"], [])
                self.assertEqual(len(plan.warnings), 1)
                self.assertIn("PACS отложены для проверки", plan.warnings[0])
                self.assertIn(JETP_URL, plan.warnings[0])
                self.assertEqual(combined.warnings, plan.warnings)

    def test_ufn_unsupported_published_code_is_deferred(self) -> None:
        """Неоднозначный текст подписанной ссылки УФН не заменяется кодом из её URL."""

        html = UFN_HTML.replace(">04.70.Bw</a>", ">неизвестный код</a>")
        plan = self._plan(self._article("ufn", html))

        self.assertEqual(plan.works[0]["pacs_codes_raw"], [])
        self.assertEqual(len(plan.warnings), 1)
        self.assertIn(UFN_URL, plan.warnings[0])

    def test_inventory_repeat_retains_warning_for_already_registered_article(self) -> None:
        """Предупреждение о поле остаётся в пустом плане уже учтённой статьи."""

        article = self._article("jetp", _jetp_html("61.72.J-, неоднозначно"))
        store = self.fixture.store()
        initial, hashes, _ = reconcile_inventory_registration(store, [article], REGISTERED_AT)
        store.commit(initial, expected_snapshot_hashes=hashes)
        before = self.fixture.snapshot()
        repeated, _, report = reconcile_inventory_registration(store, [article], REGISTERED_AT)

        self.assertEqual(repeated.works, [])
        self.assertEqual(report[0]["status"], "already_registered")
        self.assertEqual(repeated.warnings, initial.warnings)
        self.assertEqual(len(repeated.warnings), 1)
        self.assertEqual(self.fixture.snapshot(), before)

    def test_duplicate_codes_are_not_duplicate_signals(self) -> None:
        """Повтор одного опубликованного кода не создаёт одинаковые свидетельства."""

        plan = self._plan(self._article("jetp", _jetp_html("61.72.J-; 61.72.J-")))

        self.assertEqual([signal["code"] for signal in plan.works[0]["pacs_codes_raw"]], ["61.72.J-"])

    def test_other_source_extra_does_not_assign_classification(self) -> None:
        """Сходное дополнительное поле другого журнала не считается проверенным PACS."""

        article = replace(self._article("ufn"), profile=get_source_profile("jetp_letters"))

        self.assertEqual(article_pacs_signals(article), ([], []))

    def test_pacs_card_url_cannot_be_replaced_with_pdf_or_another_article(self) -> None:
        """Противоречие происхождения прерывает план, а не откладывается как форма кода."""

        for source in ("ufn", "jetp"):
            article = self._article(source)

            for wrong_url in (str(article.document.pdf_url), "https://example.invalid/other"):
                with self.subTest(source=source, wrong_url=wrong_url):
                    card = replace(article.card_response, requested_url=wrong_url, final_url=wrong_url)

                    with self.assertRaisesRegex(ValueError, "HTML-свидетельство PACS"):
                        self._plan(replace(article, card_response=card))

    def test_merge_preserves_old_signals_fields_rights_and_is_idempotent(self) -> None:
        """Повторный импорт дополняет только коды и сохраняет прежние сведения и права."""

        store = self.fixture.store()
        store.commit(ManifestPlan(rights=self.fixture.rights()))
        article = self._article("jetp")
        initial = self._plan(article)
        work = initial.works[0]
        previous_signal = {**work["pacs_codes_raw"][0], "code": "03.65.Ta"}
        work.update({
            "pacs_codes_raw": [previous_signal],
            "udc_codes_raw": [{**previous_signal, "code": "539.1"}],
            "grnti_codes_raw": [{**previous_signal, "code": "29.15.19"}],
            "mrnti_codes_raw": [{**previous_signal, "code": "29.19.29"}],
            "keywords": ["прежнее ключевое слово"], "genre": "research_article",
            "eligibility_status": "quarantined", "exclusion_reason": "Прежнее решение проверки.",
        })
        store.commit(initial)
        saved_work = copy.deepcopy(store.records("works")[0])
        saved_rights = store.records("rights")
        merged, hashes = reconcile_document_plan(store, self._plan(article))
        store.commit(merged, expected_snapshot_hashes=hashes)
        updated = store.records("works")[0]

        self.assertEqual(updated["pacs_codes_raw"], [previous_signal, *self._plan(article).works[0]["pacs_codes_raw"]])

        for field, value in saved_work.items():
            if field not in {"pacs_codes_raw", "updated_at"}:
                self.assertEqual(updated[field], value, field)

        self.assertEqual(store.records("rights"), saved_rights)
        before_repeat = self.fixture.snapshot()
        repeated, hashes = reconcile_document_plan(store, self._plan(article))
        result = store.commit(repeated, expected_snapshot_hashes=hashes)

        self.assertEqual(sum(result.inserted.values()), 0)
        self.assertEqual(sum(result.updated.values()), 0)
        self.assertEqual(result.written_blobs, 0)
        self.assertEqual(self.fixture.snapshot(), before_repeat)
        self.assertTrue(store.audit().ok)


if __name__ == "__main__":
    unittest.main()
