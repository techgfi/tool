"""Opt-in, bounded backfill of the active outreach list."""
import time
from collections import Counter
from datetime import datetime, timezone

import requests

from contact_matching import (
    _clean_email, _looks_like_person_name, company_candidates, company_size,
    job_department, small_company_founder, matches_target, role_category, select_job_contact, work_email,
)
from responsibility import scope_match
from outreach_exports import annotate_queue, job_export


class GetProspect:
    def __init__(self, key, session=None, usage=None, env=None):
        self.env = env or {}
        self.stopped = set()
        self.source = "getprospect"
        self.usage = usage
        self.key = key.strip()
        if session is None:
            session = requests.Session()
            session.trust_env = False
        self.session = session
        self.remaining = {"verify": 200, "find": 15}
        self.failures = Counter()
        self.next_find = 0
        self.stats = Counter()

    def limit_to_available(self):
        """A zero balance must stop the run before any billable call."""
        try:
            r = self.session.get("https://api.getprospect.com/v2/credits",
                                 headers={"x-api-key": self.key}, timeout=15, allow_redirects=False)
            data = self._json(r)["data"]
            for action, field in [("verify", "email_verification"), ("find", "email_search")]:
                available = data[field]["available"]
                if type(available) is not int or available < 0:
                    raise ValueError("invalid balance")
                self.remaining[action] = min(available, self.remaining[action])
        except (ValueError, TypeError, KeyError, requests.RequestException):
            self.remaining.update(verify=0, find=0)
            raise RuntimeError("GetProspect balance check failed") from None

    def lookup(self, action, payload, deadline):
        self.source = "getprospect"
        result = self._primary(action, payload, deadline)
        if not self.usage or (result and result[1] in ("valid", "invalid")):
            return result
        if action == "verify" and result and result[1] != "accept_all":
            return result
        primary_verdicts = {}
        enrow_verdicts = {}
        if result and result[0] and result[1] in ("valid", "invalid", "accept_all"):
            primary_verdicts[result[0]] = result
        for provider in (("enrow", "datagma", "minelead") if action == "find" else ("enrow",)):
            key = self.env.get(provider.upper() + "_API_KEY")
            if not key or provider in self.stopped or (deadline and time.monotonic() + 120 >= deadline):
                continue
            if provider == "minelead" and len((payload.get("full_name") or "").split(maxsplit=1)) < 2:
                continue
            if provider in ("datagma", "minelead") and not self._has_verifier():
                self.stats[provider + "_skipped_no_verifier"] += 1
                continue
            if not self.usage.reserve(provider, 4 if provider == "enrow" and action == "find" else 1):
                self.stopped.add(provider)
                continue
            self.stats[provider + "_" + action + "_attempts"] += 1
            try:
                if provider == "enrow":
                    found = self._enrow(action, payload, key)
                    if action == "verify" and found is not None:
                        enrow_verdicts[payload["email"]] = found
                else:
                    email = self._candidate(provider, payload, key)
                    if not email or not work_email(email, payload["domain"]):
                        continue
                    # Candidate quality fields differ. Always require a separate verdict,
                    # reusing any verdict already paid for in this lookup.
                    if email in primary_verdicts:
                        found = primary_verdicts[email]
                    else:
                        found = self._primary("verify", {"email": email}, deadline)
                        if found is not None:
                            primary_verdicts[email] = found
                    if found is None or found[1] == "accept_all":
                        if email in enrow_verdicts:
                            enrow_found = enrow_verdicts[email]
                        else:
                            enrow_found = self._enrow_verify(email, deadline)
                            enrow_verdicts[email] = enrow_found
                        if enrow_found is not None:
                            found = enrow_found
                if found and (found[1] == "valid" or action == "verify" and found[1] == "invalid"):
                    self.source = provider
                    return found
            except (requests.RequestException, ValueError, KeyError, AttributeError, TypeError, IndexError):
                self.stopped.add(provider)
                self.stats[provider + "_failed"] += 1
                continue
        return result

    def _has_verifier(self):
        if self.key and self.remaining["verify"] > 0:
            return True
        return bool(self.env.get("ENROW_API_KEY") and "enrow" not in self.stopped)

    def _enrow_verify(self, email, deadline):
        enrow_key = self.env.get("ENROW_API_KEY")
        if not enrow_key or "enrow" in self.stopped or (deadline and time.monotonic() + 120 >= deadline):
            return None
        if not self.usage.reserve("enrow", 1):
            self.stopped.add("enrow")
            return None
        self.stats["enrow_verify_attempts"] += 1
        try:
            return self._enrow("verify", {"email": email}, enrow_key)
        except (requests.RequestException, ValueError, KeyError, AttributeError, TypeError, IndexError):
            self.stopped.add("enrow")
            self.stats["enrow_failed"] += 1
            return None

    @staticmethod
    def _json(response):
        if response.status_code not in (200, 201, 202):
            raise ValueError("provider unavailable")
        return response.json()

    def _candidate(self, provider, payload, key):
        name, domain = payload["full_name"], payload["domain"]
        if provider == "datagma":
            url = "https://gateway.datagma.net/api/ingress/v6/findEmail"
            params = {"apiId": key, "company": domain, "fullName": name,
                      "findEmailV2Step": 3, "findEmailV2Country": "General"}
        else:
            url = "https://api.minelead.io/v1/find/"
            parts = name.split(maxsplit=1)
            if len(parts) < 2:
                return None
            first, last = parts
            params = {"key": key, "domain": domain, "firstname": first, "lastname": last}
        body = self._json(self.session.get(url, params=params, timeout=30, allow_redirects=False))
        data = body.get("data") or body
        return _clean_email(data.get("email") or data.get("professionalEmail"))

    def _enrow(self, action, payload, key):
        url = f"https://api.enrow.io/email/{action}/single"
        data = payload if action == "verify" else {
            "fullname": payload["full_name"], "company_domain": payload["domain"]}
        opts = {"headers": {"x-api-key": key}, "timeout": 10, "allow_redirects": False}
        body = self._json(self.session.post(url, json=data, **opts))
        search_id = body.get("id") or body.get("search_id")
        for delay in (1, 2, 4, 8, 0):
            row = body.get("result") or body.get("data") or body
            verdict = row.get("qualification")
            email = _clean_email(row.get("email"))
            if email and verdict in ("valid", "invalid"):
                if action == "find" or email == payload["email"]:
                    return email, verdict
                return None
            if not search_id or not delay:
                break
            time.sleep(delay)
            body = self._json(self.session.get(url, params={"id": search_id}, **opts))
        return None

    def _primary(self, action, payload, deadline):
        if not self.key or not self.remaining[action]:
            return None
        delay = max(0, self.next_find - time.monotonic()) if action == "find" else 0
        if deadline and time.monotonic() + delay + 65 >= deadline:
            self.stats["deadline"] = 1
            return None
        if delay:
            time.sleep(delay)
        if action == "find":
            self.next_find = time.monotonic() + 13
        if self.usage and not self.usage.reserve("getprospect_" + action):
            self.remaining[action] = 0
            self.stats[action + "_budget_stopped"] += 1
            return None
        self.remaining[action] -= 1
        self.stats[action + "_attempts"] += 1
        read_timeout = 60
        if deadline:
            read_timeout = max(5, min(60, int(deadline - time.monotonic() - 5)))
        try:
            response = self.session.post(
                f"https://api.getprospect.com/v2/email/{action}",
                headers={"x-api-key": self.key}, json={"data": payload},
                timeout=(5, read_timeout), allow_redirects=False,
            )
            if response.status_code not in (200, 404):
                self.stats[f"{action}_http_{response.status_code}"] += 1
                if response.status_code in (401, 402, 403):
                    self.remaining[action] = 0
                else:
                    self.failures[action] += 1
                    if self.failures[action] >= 3:
                        self.remaining[action] = 0
                return None
            self.failures[action] = 0
            body = response.json()
            data = body.get("data") or {}
            status = data.get("status")
            if status == "not_found" and action == "find":
                return "", "not_found"
            if response.status_code != 200 or body.get("success") is not True:
                self.stats[action + "_inconclusive"] += 1
                return None
            email = _clean_email(data.get("email"))
            if not email or (action == "verify" and email != payload["email"]):
                return None
            if status not in {"valid", "invalid", "accept_all"}:
                return None
            if status == "valid" and (data.get("free_email") or data.get("disposable")):
                return None
            return email, status
        except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
            self.stats[action + "_error"] += 1
            if isinstance(exc, requests.Timeout):
                self.stats[action + "_timeout"] += 1
            self.failures[action] += 1
            if self.failures[action] >= 3:
                self.remaining[action] = 0
            return None


def _is_recent_miss(stamp, now, days=60):
    """Support rolling ISO timestamps and legacy YYYY-MM miss entries."""
    if not stamp or not isinstance(stamp, str):
        return False
    text = stamp.strip()
    if len(text) == 7 and text[4] == "-":
        try:
            year, month = int(text[:4]), int(text[5:7])
            # Treat legacy month stamp as recorded at the end of that month.
            next_y, next_m = (year + 1, 1) if month == 12 else (year, month + 1)
            dt = datetime(next_y, next_m, 1, tzinfo=timezone.utc)
            return (now - dt).days < days
        except ValueError:
            return False
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (now - dt).days < days
    except ValueError:
        return False


def backfill(client, groups, companies, excluded, save, deadline):
    """Re-evaluate every live listing, including companies inside the refresh window."""
    rows, blocked, names = [], set(), []
    jobs_by_domain = {}
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    for domain, info in groups.items():
        company = companies.get(domain) or {}
        discovery = company.get("discovery") or {}
        blocked.update(discovery.get("blocked_emails") or [])
        role = company_size(company)[1]
        jobs_by_domain[domain] = int(info.get("jobs_30d") or len(info.get("openings") or ()))
        for job, jd in info["openings"]:
            blocked.update(jd.get("blocked_emails") or [])
            if jd.get("restricted"):
                blocked.update(_clean_email(p.get("email")) for p in jd.get("candidates", []))
                blocked.add(_clean_email(jd.get("contact_email")))
            decision = select_job_contact(job, jd, company)
            row = job_export(job, {**jd, "outreach": decision}, company)
            rows.append(row)
            rows.extend({**row, **extra} for extra in decision.get("additional_contacts", []))
            if (jd.get("restricted") or decision["match_status"] == "matched"
                    or company.get("mx_valid") is not True or role == "unknown"):
                continue
            for p in company_candidates(company):
                name, title = p.get("name"), p.get("title") or ""
                if (not p.get("email") and _looks_like_person_name(name)
                        and role_category(title) not in {"recruiter", "hr"}
                        and scope_match(title, job.get("location")) is not None
                        and (matches_target(title, role, [job_department(job)]) or small_company_founder(title, company))):
                    exact = title.casefold() in {t.casefold() for t in jd.get("reporting_titles", ())}
                    details = {k: p[k] for k in ("linkedin_url", "source_url", "evidence") if p.get(k)}
                    names.append((1 if exact else 2, -jobs_by_domain[domain], domain, name, title, details))
            if role == "hiring_manager":
                names.extend((0, -jobs_by_domain[domain], domain, name, "Hiring Manager", {}) for name in jd.get("manager_names", [])
                             if _looks_like_person_name(name))
    annotate_queue(rows)
    blocked.update(r.get("primary_email") or r.get("review_email") for r in rows if r["queue"] == "restricted")
    blocked.update(r.get("primary_email") for r in rows if r["queue"] == "verified")
    seen, changed = set(), set()

    def process(domain, action, payload, person=None):
        company = companies.get(domain) or {}
        if client.stats.get("save_failed") or domain in excluded or company.get("manual_override") or company.get("headcount_source") == "conflict":
            return
        discovery = dict(company.get("discovery") or {})
        checks = dict(discovery.get("checks") or {})
        identity = (domain, (payload.get("email") or payload.get("full_name")).casefold())
        if identity in seen or payload.get("email") in checks:
            return
        misses = dict(discovery.get("getprospect_misses") or {})
        skipped = dict(discovery.get("getprospect_skipped") or {})
        if person and any((p.get("name") or "").casefold() == identity[1] and p.get("email")
                          for p in company_candidates(company)):
            return
        if person and _is_recent_miss(misses.get(identity[1]), now):
            return
        if person and identity[1] in skipped:
            return
        seen.add(identity)
        result = client.lookup(action, payload, deadline)
        if not result:
            return
        email, status = result
        patch = {"domain": domain, "updated_at": now_iso, "discovery": discovery}
        usable = True
        if status == "not_found":
            misses[identity[1]] = now_iso
            discovery["getprospect_misses"] = misses
            usable = False
        elif email in blocked or not work_email(email, domain) or email in checks:
            if not person:
                return
            if status == "valid":
                reason = (
                    "blocked" if email in blocked
                    else ("domain_mismatch" if not work_email(email, domain) else "already_checked")
                )
                skipped[identity[1]] = {"email": email, "reason": reason, "at": now_iso}
                discovery["getprospect_skipped"] = skipped
            else:
                misses[identity[1]] = now_iso
                discovery["getprospect_misses"] = misses
            usable = False
        elif person and status != "valid":
            misses[identity[1]] = now_iso
            discovery["getprospect_misses"] = misses
            usable = False
        else:
            if person:
                new_alt = {**person, "email": email, "email_status": "verified", "provider": client.source}
                alts = [dict(a) for a in (company.get("alt_contacts") or []) if isinstance(a, dict)]
                merged = False
                for idx, existing_alt in enumerate(alts):
                    ex_em = _clean_email(existing_alt.get("email"))
                    ex_name = (existing_alt.get("name") or "").strip().casefold()
                    if ex_em == email or (not ex_em and ex_name and ex_name == identity[1]):
                        if (existing_alt.get("email_status") or "").strip().lower() != "invalid":
                            alts[idx] = {
                                **existing_alt,
                                **{k: v for k, v in new_alt.items() if v not in (None, "")},
                            }
                        merged = True
                        break
                if not merged:
                    alts.append(new_alt)
                patch["alt_contacts"] = alts
            checks[email] = "verified" if status == "valid" else status
            discovery["checks"] = checks
            discovery["getprospect_checks"] = sorted(set(discovery.get("getprospect_checks") or []) | {email})
            if company.get("primary_email") == email:
                patch["primary_email_verified"] = {"valid": "verified", "invalid": "invalid", "accept_all": "unverified"}[status]
        try:
            saved = save(patch, company)
        except Exception:
            client.stats["save_failed"] += 1
            client.remaining.update(verify=0, find=0)
            return
        companies[domain] = saved
        changed.add(domain)
        if saved.get("discovery") == discovery:
            client.stats[action + "_" + status] += 1
            if status == "valid" and usable:
                client.stats[client.source + "_valid"] += 1
        else:
            client.stats["concurrent_update"] += 1
            excluded.add(domain)

    for queue in ("check_mailbox", "review_role"):
        queue_rows = [
            r for r in rows
            if r["queue"] == queue and r.get("primary_email_verified") in ("mx_valid", "unverified", "unknown")
        ]
        queue_rows.sort(key=lambda r: (-jobs_by_domain.get(r["domain"], 0), r["domain"]))
        for row in queue_rows:
            domain = row["domain"]
            email = work_email(row.get("primary_email") or row.get("review_email"), domain)
            company = companies.get(domain) or {}
            email_host = email.partition("@")[2].casefold() if email else ""
            if email and email not in blocked and (
                company.get("mx_valid") is True
                or (email_host != domain.casefold() and row.get("primary_email_verified") != "invalid")
            ):
                process(domain, "verify", {"email": email})
    # Always verify all eligible known mailboxes before spending scarce find credits.
    for _, _, domain, name, title, details in sorted(names, key=lambda item: (item[0], item[1], item[2], item[3])):
        process(domain, "find", {"full_name": name, "domain": domain}, {"name": name, "title": title, **details})
    return changed
