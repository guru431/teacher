"""«Сегодня» у семьи, а не у сервера.

Момент хранится в UTC — это правильно и не меняется. День считается в зоне
семьи: разбор в 00:30 понедельника по Москве попадал в воскресенье, и вместе с
ним туда же уезжали серия дней, недельная цель и «что сегодня» на карточке.
"""

from datetime import UTC, date, datetime

from app.clock import day_starts_at, local_date, local_day


def test_night_before_school_belongs_to_the_local_day():
    """00:30 понедельника по Москве — это понедельник, а не воскресенье."""
    assert local_day("2026-09-07T00:30:00+03:00") == "2026-09-07"
    # Тот же момент, записанный в UTC.
    assert local_day("2026-09-06T21:30:00+00:00") == "2026-09-07"


def test_local_date_reads_the_moment_it_is_given():
    assert local_date(datetime(2026, 9, 6, 21, 30, tzinfo=UTC)) == date(2026, 9, 7)


def test_day_boundary_is_a_comparable_utc_stamp():
    """Граница суток — момент, чтобы сравнение ложилось на метки как есть."""
    assert day_starts_at(date(2026, 9, 7)) == "2026-09-06T21:00:00+00:00"


def test_the_streak_does_not_break_on_a_late_night_session(client, conn_factory, accounts):
    """Занятие поздним вечером и следующим утром — это два дня подряд.

    В UTC-сутках вечер воскресенья и полночь понедельника по Москве попадали в
    один день, и серия из двух дней считалась одним.
    """
    from app.tutor.motivation import streak_of
    from app.tutor.store import add_task, start_session

    with conn_factory() as conn:
        task = add_task(conn, 1, "Задача", datetime(2026, 9, 6, 15, 0, tzinfo=UTC))
        session = start_session(conn, 1, task, datetime(2026, 9, 6, 15, 0, tzinfo=UTC))
        for moment in (
            # Воскресенье, 18:00 по Москве.
            datetime(2026, 9, 6, 15, 0, tzinfo=UTC),
            # Понедельник, 00:30 по Москве — в UTC это ещё воскресенье.
            datetime(2026, 9, 6, 21, 30, tzinfo=UTC),
        ):
            conn.execute(
                "INSERT INTO message (session_id, role, content, created_at)"
                " VALUES (?, 'child', 'Мой ответ: 15', ?)",
                (session, moment.isoformat()),
            )
        conn.commit()

        assert streak_of(conn, 1, date(2026, 9, 7)) == 2
