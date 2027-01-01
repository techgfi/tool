"""Reserve one API attempt before sending. Never overwrite a concurrent debit."""
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from threading import Lock


def _is_unique_violation(exc):
    code = getattr(exc, "code", None)
    if str(code or "") == "23505":
        return True
    msg = str(exc).lower()
    return "23505" in msg or "duplicate key" in msg


def _is_missing_rpc(exc):
    code = str(getattr(exc, "code", None) or "").upper()
    if code in {"PGRST202", "42883"}:
        return True
    msg = str(exc).lower()
    return "pgrst202" in msg or "42883" in msg or ("reserve_enrichment_credit" in msg and "could not find" in msg)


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
        self.credits = Counter()
        self.errors = set()
        self._rpc_supported = callable(getattr(db, "rpc", None))

    def _reserve_via_rpc(self, provider, bucket, limit, cost, key):
        try:
            receipt = self.db.rpc("reserve_enrichment_credit", {
                "p_provider": provider, "p_month": bucket,
                "p_limit": limit, "p_cost": cost,
            }).execute().data
        except Exception as exc:
            if _is_missing_rpc(exc):
                self._rpc_supported = False
                return None
            raise
        if isinstance(receipt, bool) or not isinstance(receipt, (int, float, Decimal)):
            self._rpc_supported = False
            return None
        val = float(receipt)
        if val >= 0:
            self.balances[key] = val
            self.attempts[provider] += 1
            self.credits[provider] += cost
            return True
        # Legacy RPC returns -1 for non-apollo/hunter/snov providers or non-monthly buckets.
        rows = (
            self.db.table("enrichment_api_usage")
            .select("credits_used")
            .eq("provider", provider)
            .eq("month", bucket)
            .execute()
            .data
        )
        old = float(rows[0]["credits_used"]) if rows else None
        self.balances[key] = old
        if (old or 0.0) + cost > limit:
            return False
        self._rpc_supported = False
        return None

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
                if self._rpc_supported:
                    rpc_result = self._reserve_via_rpc(provider, bucket, limit, cost, key)
                    if rpc_result is not None:
                        return rpc_result

                def query():
                    return self.db.table("enrichment_api_usage")

                def current(q):
                    return q.eq("provider", provider).eq("month", bucket)

                cas_conflicts = 0
                for _ in range(3):
                    if key not in self.balances:
                        rows = current(query().select("credits_used")).execute().data
                        self.balances[key] = float(rows[0]["credits_used"]) if rows else None
                    old = self.balances[key]
                    total = (old or 0) + cost
                    if total > limit:
                        return False
                    values = dict(credits_used=total, monthly_limit=limit, updated_at=now.isoformat(),
                                  last_status="reserved")
                    if old is None:
                        try:
                            write = query().insert(dict(values, provider=provider, month=bucket))
                            res = write.execute()
                        except Exception as exc:
                            if _is_unique_violation(exc):
                                self.balances.pop(key, None)
                                continue
                            raise
                    else:
                        write = current(query().update(values)).eq("credits_used", old)
                        res = write.execute()
                    if res.data:
                        self.balances[key] = total
                        self.attempts[provider] += 1
                        self.credits[provider] += cost
                        return True
                    self.balances.pop(key, None)
                    cas_conflicts += 1
                    if cas_conflicts >= 2:
                        self.errors.add(provider)
                        return False
                return False
            except Exception:
                self.errors.add(provider)
                return False
