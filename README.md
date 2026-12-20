# ruPhysBERT

Дипломный проект Дмитрия Оберемка под руководством Андрея Куратова.
Проверяем, помогает ли дополнительное предварительное обучение ruSciBERT
на русскоязычных статьях по физике лучше восстанавливать пропущенные токены
и классифицировать статьи по подразделам физики.

Из карточек и PDF собран корпус физических статей. На нём дообучена
ruPhysBERT для восстановления пропусков. Для классификации по PACS,
краткого содержания и подбора ключевых слов есть отдельные модели.
[Результаты и план до отчёта](docs/RESULTS.md) ·
[Четыре модели и их качество](docs/MODELS.md) ·
[Состояние корпуса и исследования](docs/PROJECT_STATUS.md).

## Структура

- [scripts/](scripts/) — команды сбора, регистрации, извлечения
  и проверки данных.
- [src/](src/) — реализация этих команд: `collect/` читает источники,
  `corpus/` ведёт реестры, `preprocess/` обрабатывает тексты.
- [manifests/](manifests/) — схемы, примеры и локальные реестры.
- [notebooks/](notebooks/) — эксперименты по токенизации, классификации
  и MLM. [Как запустить и где взять входные данные](notebooks/README.md).
- [tests/](tests/) — автоматические проверки сборщиков, реестров и обработки.
- [docs/](docs/README.md) — план исследования, устройство проекта и инструкции.
- [reports/](reports/) — отчёт НИР.

Исходные файлы, извлечённые тексты и подборки лежат в `data/`, метрики
и веса — в `artifacts/experiments/`. Рабочие реестры, данные и результаты
запусков хранятся локально. В свежем клоне можно запустить тесты, для
повторения опытов понадобятся сохранённые наборы и веса.

## Запуск

Выполняйте команды из корня репозитория. Окружение проверено на Python 3.14.

```bash
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests
```

Для Jupyter установите `requirements-notebooks.txt` и выберите ядро
`.venv/bin/python`. Для OCR нужен Tesseract с языковыми пакетами `rus`
и `eng`. [OCR и извлечение текста](docs/PARSERS.md#4-извлечение-текста-из-pdf-pdf_textpy).

Если рабочая очередь и реестры уже созданы, их можно проверить локально:

```bash
.venv/bin/python scripts/collect_continuously.py status
.venv/bin/python scripts/register_continuously.py status
.venv/bin/python scripts/validate_manifests.py --strict
```

[Сбор и регистрация](docs/JOURNAL_SCRAPING.md) ·
[Архитектура и форматы данных](docs/ARCHITECTURE.md).

## Исследование

Гипотезы, наборы данных и правила итогового сравнения зафиксированы
в [плане](docs/PLAN.md). Историю принятых решений ведём в
[DECISIONS.md](docs/DECISIONS.md). Для обсуждения с научным руководителем
есть [закрытый рабочий Google Doc](https://docs.google.com/document/d/1vGZf0AHvZ7xSU9tAO8pq1zRjB3PX-vWJBOpoi_SA5v4/edit?tab=t.0).
