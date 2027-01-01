from unittest.mock import Mock
from scraper_utils import apply_poll_holds, record_sustain_scrapes


def test_defer_only_daily_boards_with_observed_hold():
    db = Mock()
    query = db.table.return_value.select.return_value.eq.return_value
    query.execute.return_value.data = [
        {"board": str(i), "reason": "quiet"} for i in (1, 2, 3)
    ]
    rows = [{"id": 1}, {"id": 2, "poll_frequency": "weekly"},
            {"id": 3, "poll_frequency": "paused"}, {"id": 4}]
    assert apply_poll_holds(db, rows, "jobs_sustain") == rows[1:]
    db.table.return_value.select.return_value.eq.assert_called_with("src", "jobs_sustain")
    query.execute.side_effect = TimeoutError
    assert apply_poll_holds(db, rows, "jobs_sustain") == rows


def test_sustain_observation_needs_no_main_board_or_url():
    db = Mock()
    obs = [{"company_sustain_id": 19, "status": "failed", "reason": "http_429"}]
    assert record_sustain_scrapes(db, obs) == (1, 0)
    db.table.assert_called_once_with("scrapes")
    item = db.table.return_value.upsert.call_args.args[0][0]
    assert item["company_sustain_id"] == 19 and item["status"] == "failed"
    assert "ats_website_id" not in item
