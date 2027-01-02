from datetime import date
import threading
import time
from unittest.mock import MagicMock, patch

from level4 import public_boards
from level4.public_boards import select_openings


def test_fresh_openings_are_not_buried_at_the_end_of_a_backlog():
    def role(key, date, location):
        return {"job_url": key, "published_date": date, "location": location}

    boards = [[role("old" + str(i), "2026-12-01", "Pune, India") for i in range(40)]
              + [role("new", "2026-12-30", "Mumbai, India"), role("abroad", "2026-12-31", "Boston, US")],
              [role("new", "2026-12-30", "Mumbai, India"), role("solo", "2026-12-27", "Delhi, India")]]
    picked = select_openings(boards, date(2027, 1, 1), backlog_per_board=3)
    urls = [x["job_url"] for batch in picked for x in batch]
    assert sorted(urls) == ["abroad", "new", "old0", "old1", "old2", "solo"]
    assert picked[0][-1]["job_url"] == "new"
    assert picked[1][-1]["job_url"] == "solo"


def test_run_serializes_workday_and_keeps_other_feeds_parallel():
    boards = [
        {"id": "w1", "ats": "workday", "url": "https://a.wd1.myworkdayjobs.com/s", "sustain": False, "company": "WD1"},
        {"id": "g1", "ats": "greenhouse", "url": "https://boards.greenhouse.io/a", "sustain": False, "company": "GH1"},
        {"id": "w2", "ats": "workday", "url": "https://b.wd3.myworkdayjobs.com/s", "sustain": False, "company": "WD2"},
        {"id": "a1", "ats": "ashby", "url": "https://jobs.ashbyhq.com/a", "sustain": False, "company": "AS1"},
    ]
    lock = threading.Lock()
    wd_active = 0
    wd_max_active = 0
    order = []
    other_threads = set()
    real_sleep = time.sleep

    def fake_collect_board(board, known):
        nonlocal wd_active, wd_max_active
        if board["ats"] == "workday":
            with lock:
                wd_active += 1
                wd_max_active = max(wd_max_active, wd_active)
                order.append(board["id"])
            real_sleep(0.02)
            with lock:
                wd_active -= 1
            return [], "ok", None
        with lock:
            other_threads.add(threading.get_ident())
        real_sleep(0.02)
        return [], "ok", None

    db = MagicMock()
    with (
        patch.object(public_boards, "targets", return_value=boards),
        patch.object(public_boards, "load_existing_urls", return_value=set()),
        patch.object(public_boards, "_collect_board", side_effect=fake_collect_board),
        patch.object(public_boards.time, "sleep") as sleep,
        patch.object(public_boards.random, "uniform", return_value=0.5),
    ):
        public_boards.run(db, preview=False)

    assert wd_max_active == 1
    assert order == ["w1", "w2"]
    assert len(other_threads) == 2
    sleep.assert_called_once_with(public_boards.WORKDAY_BOARD_DELAY + 0.5)
    logged = db.table.return_value.upsert.call_args.args[0]
    assert len(logged) == 4
    assert all(row["status"] == "empty" for row in logged)


def test_workday_429_cooldown_retry_after_and_circuit_breaker():
    boards = [
        {"id": f"w{i}", "ats": "workday", "url": f"https://b{i}.wd1.myworkdayjobs.com/s", "sustain": False, "company": f"B{i}"}
        for i in range(5)
    ]
    side_effects = [
        ([], "http_429", 45.0),
        ([], "ok", None),
        ([], "http_429", None),
        ([], "http_429", None),
        ([], "http_429", 120.0),
    ]
    db = MagicMock()
    with (
        patch.object(public_boards, "targets", return_value=boards),
        patch.object(public_boards, "load_existing_urls", return_value=set()),
        patch.object(public_boards, "_collect_board", side_effect=side_effects) as collect_mock,
        patch.object(public_boards.time, "sleep") as sleep,
        patch.object(public_boards.random, "uniform", return_value=1.0),
    ):
        public_boards.run(db, preview=False)

    # First 4 boards run; then breaker trips after 3 consecutive 429s? No: w1 reset counter!
    # Sequence: w0=429 (c=1, wait 46), w1=ok (c=0, wait 3), w2=429 (c=1, wait 21), w3=429 (c=2, wait 41), w4=429 (c=3).
    assert collect_mock.call_count == 5
    assert [c.args[0] for c in sleep.call_args_list] == [46.0, 3.0, 21.0, 41.0]

    # Now verify breaker skips remaining boards as failed (never success/empty).
    db2 = MagicMock()
    with (
        patch.object(public_boards, "targets", return_value=boards),
        patch.object(public_boards, "load_existing_urls", return_value=set()),
        patch.object(public_boards, "_collect_board", side_effect=[([], "http_429", None)] * 5) as collect_mock,
        patch.object(public_boards.time, "sleep") as sleep,
        patch.object(public_boards.random, "uniform", return_value=1.0),
    ):
        try:
            public_boards.run(db2, preview=False)
        except RuntimeError as exc:
            assert "All public feeds failed" in str(exc)
        else:
            raise AssertionError("Expected RuntimeError when all Workday boards fail/skip")

    assert collect_mock.call_count == public_boards.WORKDAY_MAX_CONSECUTIVE_429
    assert [c.args[0] for c in sleep.call_args_list] == [21.0, 41.0]
    logged = db2.table.return_value.upsert.call_args.args[0]
    assert [row["status"] for row in logged] == ["failed"] * 5
