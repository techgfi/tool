from datetime import date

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
