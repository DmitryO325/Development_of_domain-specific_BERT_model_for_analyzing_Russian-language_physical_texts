# Документация ruPhysBERT

## Исследование

- [Результаты НИР в Word](../reports/ruPhysBERT_НИР_2026-12-16.docx) — черновик раздела для декабрьского отчёта.
- [RESULTS.md](RESULTS.md) — результаты четырёх задач, ограничения выводов и план до отчёта.
- [PLAN.md](PLAN.md) — гипотезы H1–H3, выборки, метрики и roadmap.
- [PROJECT_STATUS.md](PROJECT_STATUS.md) — состояние корпуса, измерения
  и результаты опытов.
- [DECISIONS.md](DECISIONS.md) — принятые решения и их основания.
- [LITERATURE_REVIEW.md](LITERATURE_REVIEW.md) — обзор работ по теме.
- [RESOURCES.md](RESOURCES.md) — источники, модели и наборы данных.
- [Ноутбуки](../notebooks/README.md) — запуск, входные данные и результаты.

## Сбор и обработка

- [ARCHITECTURE.md](ARCHITECTURE.md) — действующий конвейер и каталоги.
- [Журнальные сборщики](JOURNAL_SCRAPING.md) — УФН, ЖЭТФ, «Письма в ЖЭТФ»,
  «Квантовая электроника», общая очередь и регистрация.
- [Журналы Иоффе](IOFFE_SCRAPING.md), [API ОИЯИ](JINR_API.md),
  [API Math-Net](MATHNET_API.md), [сбор публичных страниц Math-Net](MATHNET_SCRAPING.md).
- [PARSERS.md](PARSERS.md) — разбор страниц, PDF и RSS, команды извлечения.
- [TEXT_CLEANING.md](TEXT_CLEANING.md) — правила очистки и проверка изменений.
- [SOURCE_AUDIT.md](SOURCE_AUDIT.md) — условия работы с источниками.
- [Паспорт корпуса](cards/CORPUS_V1.md) — идентификаторы, поля реестров
  и правила подготовки выборок.
- [Схемы](../manifests/schemas/) и [примеры записей](../manifests/templates/README.md).

## Ручные проверки

- [OCR](OCR_QA_PROTOCOL.md) — как считать CER и WER и проверять порядок чтения.
  Примеры — [пилот УФН](UFN_OCR_PILOT.md) и [пилот ОИЯИ](JINR_PILOT.md).
- [Пробная разметка H2](H2_PRACTICE_START.md) — бланки и порядок работы.
- [Правила H2](H2_LABELING.md), [дерево решений](H2_DECISION_TREE_DRAFT.md)
  и [выписка ГРНТИ](cards/GRNTI_2025.md).
- [Шаблоны бланков и протоколов](templates/).
- [Словарь проекта](GLOSSARY.md).

[Выгрузка исходного плана от 20.05.2026](plan_from_google.txt) сохранена для истории.
