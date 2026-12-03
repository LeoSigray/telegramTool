"""Офлайн-замер: python -m tests.bench_catalog_index (только синтетические данные).

Cold = первый проход после закрытия заново созданной БД; кеш ОС не очищается.
Warm = повторы с прогретым кешем файлов ОС; каждый вызов открывает SQLite заново.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import platform
import random
import sqlite3
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from parsing.smart.catalog_index import _PUBLIC, index_path, lookup_source_ids, refresh_source_index
from parsing.smart.store import Store, iso


NOW = datetime(2026, 6, 1, tzinfo=timezone.utc)
SINCE = NOW - timedelta(days=14)
LIMIT = 8
QUERIES = [
    ("редкая фраза",),
    ("ищу подрядчика", "монтаж окон"),
    ("обсуждение",),
    ("неизвестная фраза",),
]
FILLER = "новости рынка события итоги вопрос ответы контакты пример обсуждаем сегодня планы совет рекомендации отзывы".split()


def make_fixture(path: Path, sources: int, per_source: int, seed: int) -> None:
    rng = random.Random(seed)
    with closing(Store(str(path))) as store, store.c:
        store.c.executemany("INSERT INTO sources(chat_id, username, kind) VALUES (?, ?, ?)", (
            (i, "" if i % 11 == 0 else f"synthetic_{i}",
             "user" if i % 13 == 0 else "channel" if i % 5 == 0 else "group")
            for i in range(1, sources + 1)
        ))
        dates = [iso(NOW - timedelta(days=i)) for i in range(38)]

        def rows():
            for source in range(1, sources + 1):
                for msg in range(1, per_source + 1):
                    # Простые нижнерегистровые слова: instr в scan и FTS5 совпадают
                    # по границам токенов на этом корпусе (вне его это не обещание).
                    phrases = []
                    if source % 31 == 0 and msg % 11 == 0:
                        phrases.append("редкая фраза")
                    if source % 17 == 0 and msg % 7 == 0:
                        phrases.append("ищу подрядчика")
                    if source % 9 == 0 and msg % 5 == 0:
                        phrases.append("монтаж окон")
                    if msg % 13 == 0:
                        phrases.append("обсуждение")
                    words = rng.choices(FILLER, k=18)
                    text = " ".join(words[:8] + phrases + words[8:])
                    yield source, msg, int(source % 5 == 0 and msg % 3 == 0), rng.choice(dates), text

        store.c.executemany("INSERT INTO messages(source_id, msg_id, is_post, date, text) VALUES (?, ?, ?, ?, ?)",
                            rows())


def scan_source_ids(path: Path, phrases: tuple[str, ...]) -> list[int]:
    matches = " OR ".join("instr(' ' || m.text || ' ', ?) > 0" for _ in phrases)
    sql = f"""
        SELECT s.chat_id
        FROM sources AS s CROSS JOIN messages AS m ON m.source_id = s.chat_id
        WHERE {_PUBLIC} AND m.date >= ? AND ({matches})
        GROUP BY s.chat_id ORDER BY MAX(m.date) DESC, s.chat_id LIMIT ?
    """
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        return [r[0] for r in conn.execute(sql, (iso(SINCE), *(f" {p} " for p in phrases), LIMIT))]


def timed(fn):
    start = perf_counter()
    result = [fn(phrases) for phrases in QUERIES]
    return (perf_counter() - start) * 1000 / len(QUERIES), result


def result_range(results):
    return f"{min(results):.3f}–{max(results):.3f} ms/query (median {median(results):.3f})"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", type=int, default=1200)
    parser.add_argument("--messages-per-source", type=int, default=80)
    parser.add_argument("--seed", type=int, default=1729)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--warm-repeats", type=int, default=5)
    args = parser.parse_args()
    if min(args.sources, args.messages_per_source, args.runs, args.warm_repeats) < 1:
        parser.error("Размеры корпуса и число повторов должны быть положительными")

    measurements = {name: {"cold": [], "warm": []} for name in ("scan", "FTS5")}
    print(f"Python {platform.python_version()}, SQLite {sqlite3.sqlite_version}, "
          f"{args.sources:,} sources × {args.messages_per_source:,} messages, seed={args.seed}")
    for run in range(args.runs):
        with TemporaryDirectory(prefix="bench-catalog-") as tmp:
            path = Path(tmp) / "fixture.db"
            make_fixture(path, args.sources, args.messages_per_source, args.seed)
            start = perf_counter()
            indexed = refresh_source_index(str(path), NOW - timedelta(days=30))
            build_ms = (perf_counter() - start) * 1000
            start = perf_counter()
            unchanged = refresh_source_index(str(path), NOW - timedelta(days=30))
            refresh_ms = (perf_counter() - start) * 1000
            assert unchanged == 0, f"Refresh rewrote {unchanged} unchanged rows"
            implementations = {
                "scan": lambda phrases: scan_source_ids(path, phrases),
                "FTS5": lambda phrases: lookup_source_ids(str(path), phrases, SINCE, limit=LIMIT),
            }
            # Меняем порядок, чтобы одна реализация не получала систематическое преимущество.
            order = tuple(implementations) if run % 2 == 0 else tuple(reversed(implementations))
            results = {}
            for repeat in range(1 + args.warm_repeats):
                mode = "cold" if repeat == 0 else "warm"
                for name in order:
                    ms, results[name] = timed(implementations[name])
                    measurements[name][mode].append(ms)
                if results["scan"] != results["FTS5"]:
                    raise SystemExit(f"Ordered candidate mismatch: {results}")
            print(f"Run {run + 1}: {indexed:,} indexed messages, {index_path(str(path)).stat().st_size:,} bytes, "
                  f"build {build_ms:.1f} ms, no-op refresh {refresh_ms:.1f} ms, "
                  f"candidates/query {[len(ids) for ids in results['FTS5']]} (exact ordered agreement)")
    for mode in ("cold", "warm"):
        print(f"{mode:4}: scan {result_range(measurements['scan'][mode])}; "
              f"FTS5 {result_range(measurements['FTS5'][mode])}")
    print(f"Ordered agreement: {len(QUERIES) * args.runs * (1 + args.warm_repeats)} comparisons")


if __name__ == "__main__":
    main()
