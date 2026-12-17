"""Запись итогов команд журнального сбора."""

from __future__ import annotations

import sys

from collections.abc import Callable
from pathlib import Path
from typing import Any

from .ioffe_http import IoffeError


def write_run_summary(
    state_dir: Path,
    summary: dict[str, Any],
    summary_path: Path | None,
    *,
    write_record: Callable[[Path, dict[str, Any]], None],
) -> bool:
    """Записать итоги по обоим путям и вернуть успех всех записей."""

    paths = [state_dir / "last_run.json"]

    if summary_path is not None and summary_path not in paths:
        paths.append(summary_path)

    complete = True

    for path in paths:
        try:
            write_record(path, summary)

        except (OSError, IoffeError, ValueError, TypeError) as exception:
            message = f"Не удалось сохранить итог запуска: {exception}"
            print(message, file=sys.stderr)
            complete = False
            # Именованный итог сообщает очереди о сбое записи и запрещает повтор.
            summary.update(status="error", error=message, retryable_error=False)

    return complete
