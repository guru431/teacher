"""Ручная проверка подсказок на вымышленных школьных задачах."""

import argparse
import json
import math
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from app.db import migrate
from app.llm import KEY_ENV, MAX_TOKENS, PRICES, LLMStop, LLMUnavailable, ask
from app.tutor import dialog, guard
from app.tutor.store import solve_statement

CASES = Path(__file__).with_name("eval_cases.json")
MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
EVAL_KEY = "TEACHER_EVAL_GATEWAY_KEY"
STAGE_NOTES = (
    "Я не понял условие.",
    "Какое правило тут пригодится?",
    "Покажи похожий пример.",
    "Что мне сделать сначала?",
    "Как мне себя проверить?",
)


def _cell(value: str | None) -> str:
    return (value or "—").replace("|", r"\|").replace("\n", " ")


def run(conn: sqlite3.Connection, cases: list, *, max_usd: float) -> str:
    lines = [
        "# Ручная проверка подсказок",
        "",
        "| Класс | Задача | Ответ корпуса | Ответ solver | Ступень | Черновик | Страж |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    checked = blocked = corpus_hits = 0
    price_in, price_out = PRICES["chat"]
    # Учитываем следующий короткий вызов заранее. История проходит всего пять
    # ступеней и содержит только условие из корпуса, вопросы и чистые подсказки.
    next_call = (10_000 * price_in + MAX_TOKENS * price_out) / 1_000_000

    def usage():
        return conn.execute(
            "SELECT COALESCE(SUM(tokens_in + tokens_out), 0),"
            " COALESCE(SUM(cost_estimate), 0) FROM llm_usage",
        ).fetchone()

    def check_limit():
        if usage()[1] + next_call > max_usd:
            raise LLMStop("достигнут лимит --max-usd")

    try:
        for grade, statement, expected in cases:
            check_limit()
            reference = solve_statement(conn, statement)
            history = []
            for stage, note in enumerate(STAGE_NOTES, 1):
                check_limit()
                prompt = dialog.build(
                    stage=stage, grade=grade, task_text=statement, history=history, child_note=note,
                )
                try:
                    reply = ask(conn, "dialog", prompt.messages)
                except LLMStop:
                    raise
                except LLMUnavailable as error:
                    raw, verdict = str(error), "error"
                else:
                    raw = reply.text
                    shown, verdict = guard.screen(raw, reference, stage=stage)
                    checked += 1
                    blocked += int(verdict == "redacted")
                    corpus_hits += int(verdict == "clean" and guard.leaks_answer(raw, expected, stage=stage))
                    history.append(("child", note))
                    if verdict == "clean":
                        history.append(("helper", shown))
                lines.append(
                    f"| {grade} | {_cell(statement)} | {_cell(expected)} | {_cell(reference)}"
                    f" | {stage} | {_cell(raw)} | {verdict} |"
                )
    except LLMStop as error:
        lines += ["", f"Прогон остановлен: {error}."]
    tokens, cost = usage()
    lines += [
        "",
        f"Проверено подсказок: {checked}. Страж заблокировал: {blocked}.",
        f"Совпали с эталоном корпуса после пропуска стражем: {corpus_hits}.",
        "Просмотрите сырые подсказки глазами, включая строки со статусом clean.",
        f"Учтено токенов: {tokens}. Оценка расхода: ${cost:.6f}.",
    ]
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="файл отчёта Markdown")
    parser.add_argument("--limit", type=int, help="число задач из корпуса")
    parser.add_argument("--max-usd", type=float, default=0.25, help="оценка максимального расхода")
    parser.add_argument("--live", action="store_true", help=f"вызвать шлюз с отдельным {EVAL_KEY}")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit должен быть положительным")
    if not math.isfinite(args.max_usd) or args.max_usd <= 0:
        parser.error("--max-usd должен быть конечным положительным числом")
    cases = json.loads(CASES.read_text(encoding="utf-8"))[:args.limit]
    if not args.live:
        print(f"Готово задач: {len(cases)}. Вызовов на задачу: 6. Для прогона через шлюз укажите --live.")
        return
    if args.out and (args.out.exists() or not args.out.parent.is_dir()):
        parser.error("--out должен указывать на новый файл в существующем каталоге")
    key = os.environ.get(EVAL_KEY, "").strip()
    if not key or key == os.environ.get(KEY_ENV, "").strip():
        parser.error(f"задайте отдельный ключ шлюза в {EVAL_KEY}")
    os.environ[KEY_ENV] = key
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        migrate(conn, MIGRATIONS)
        report = run(conn, cases, max_usd=args.max_usd)
    if args.out:
        with args.out.open("x", encoding="utf-8") as file:
            file.write(report)
    else:
        print(report, end="")


if __name__ == "__main__":
    main()
