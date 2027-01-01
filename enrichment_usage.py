"""Reserve one API attempt before sending. Never overwrite a concurrent debit."""
from collections import Counter
from datetime import datetime, timezone
from threading import Lock


class Usage:
    LIMITS = {
        "tinysearch": (450, "day"), "tinyfetch": (900, "day"),
        "tavily": (990, "month"), "brightdata": (4500, "month"),
        "exa": (1200, "month"), "firecrawl": (450, "month"),
        "getprospect_find": (50, "month"), "getprospect_verify": (1250, "lifetime"),
        "datagma": (90, "month"), "minelead": (25, "month"),
        "enrow": (200, "month"),  # units of 0.25 credits
    }

    def __init__(self, db):
        self.db = db
        self.lock = Lock()
        self.balances = {}
        self.attempts = Counter()
        self.errors = set()

    def reserve(self, provider, cost=1):
        limit, period = self.LIMITS[provider]
        now = datetime.now(timezone.utc)
        bucket = {"month": now.strftime("%Y-%m"), "day": now.date().isoformat(),
                  "lifetime": "lifetime"}[period]
        key = (provider, bucket)
        with self.lock:
            if provider in self.errors:
                return False
            try:
                def query():
                    return self.db.table("enrichment_api_usage")

                def current(q):
                    return q.eq("provider", provider).eq("month", bucket)

                for attempt in range(2):
                    if key not in self.balances:
                        rows = current(query().select("credits_used")).execute().data
                        self.balances[key] = rows[0]["credits_used"] if rows else None
                    old = self.balances[key]
                    total = (old or 0) + cost
                    if total > limit:
                        return False
                    values = dict(credits_used=total, monthly_limit=limit, updated_at=now.isoformat(),
                                  last_status="reserved")
                    if old is None:
                        write = query().insert(dict(values, provider=provider, month=bucket))
                    else:
                        write = current(query().update(values)).eq("credits_used", old)
                    if write.execute().data:
                        self.balances[key] = total
                        self.attempts[provider] += 1
                        return True
                    self.balances.pop(key, None)
                    if attempt == 1:
                        self.errors.add(provider)
                        return False
            except Exception:
                self.errors.add(provider)
                return False
