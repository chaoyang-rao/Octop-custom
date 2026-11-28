"""Read-only company inference analytics, scoped to the current center identity."""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from octop.infra.auth.enterprise import center_for
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.users.identity import User
from octop.infra.users.permissions import user_has_permission
from octop.infra.users.resource_policy import token_quota_of

METRICS = ("requests", "input_tokens", "output_tokens", "total_tokens", "estimated_requests")


def invalid_range() -> OctopError:
    return OctopError.localized(ErrorCode.DORA_MODEL_INVALID_REQUEST)


class CompanyUsageAnalysis:
    def __init__(self, server: Any) -> None:
        self.server = server
        self.services = server.services
        self.repo = self.services.repos.company_model_usage_repo
        self.timezone = self.services.config.default_timezone
        self.zone = ZoneInfo(self.timezone)

    def principal(self, user: User) -> User:
        center_for(self.server).require_employee(user)
        owner = self.server.user_manager.get_by_id(user.id)
        if owner is None or not user_has_permission(owner, "token_usage"):
            raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
        return cast(User, owner)

    def window(self, days: int, start: date | None, end: date | None) -> tuple[int, int]:
        clock = int(time.time())
        now = clock + 1
        if start is None and end is None:
            if not 1 <= days <= 366:
                raise invalid_range()
            return now - days * 86400, now
        if start is None or end is None or end < start or (end - start).days >= 366:
            raise invalid_range()
        if end > datetime.fromtimestamp(clock, self.zone).date():
            raise invalid_range()
        since = int(datetime.combine(start, datetime.min.time(), self.zone).timestamp())
        until = min(
            now,
            int(
                datetime.combine(
                    end + timedelta(days=1), datetime.min.time(), self.zone
                ).timestamp()
            ),
        )
        return since, until

    def summary(
        self, user: User, days: int = 30, start: date | None = None, end: date | None = None
    ) -> dict[str, Any]:
        owner = self.principal(user)
        since, until = self.window(days, start, end)
        span = until - since
        # The preceding interval has exactly the same elapsed duration. Previous
        # bins align to current calendar days, including partial days and DST.
        bins: dict[int, dict[str, Any]] = {}
        cursor = since
        calendar: list[str] = []
        while cursor < until:
            local = datetime.fromtimestamp(cursor, self.zone)
            day = local.date().isoformat()
            boundary = datetime.combine(
                local.date() + timedelta(days=1), datetime.min.time(), self.zone
            )
            stop = min(until, int(boundary.timestamp()))
            calendar.append(day)
            for period, left, right in [
                ("current", cursor, stop),
                ("previous", cursor - span, stop - span),
            ]:
                bins[left] = {"period": period, "day": day, "range_start": left, "range_end": right}
            cursor = stop
        aggregates = self.repo.bins(
            [(left, item["range_end"]) for left, item in sorted(bins.items())],
            None if owner.is_admin else owner.id,
        )
        names = {u.id: u.label for u in self.server.user_manager.list()}
        grouped: dict[str, dict[tuple[int, str], dict[str, Any]]] = {"current": {}, "previous": {}}
        series: dict[str, list[dict[str, Any]]] = {"current": [], "previous": []}
        for row in aggregates:
            meta = bins[row.pop("bucket_start")]
            row["member_name"] = names.get(row["user_id"], str(row["user_id"]))
            period = meta["period"]
            series[period].append({**row, **meta})
            key = (row["user_id"], row["model"])
            target = grouped[period].setdefault(
                key, {**row, **dict.fromkeys(METRICS, 0), "last_used": 0}
            )
            for name in METRICS:
                target[name] += row[name]
            target["last_used"] = max(target["last_used"], row["last_used"])
        quotas = []
        allowed_ids = list(names) if owner.is_admin else [owner.id]
        policies = self.services.user_policy_repo.list_by_user_ids(allowed_ids)
        for uid, rows in policies.items():
            quota = token_quota_of(next((row for row in rows if row.name == "token_quota"), None))
            if quota is not None:
                quotas.append(
                    {
                        "user_id": uid,
                        "member_name": names.get(uid, str(uid)),
                        "quota": quota,
                        "used": self.services.usage_repo.total_tokens_for_user(uid),
                    }
                )
        current = sorted(
            grouped["current"].values(),
            key=lambda row: (-row["total_tokens"], row["user_id"], row["model"]),
        )
        generated = int(time.time())
        offset = datetime.fromtimestamp(generated, self.zone).strftime("%z")
        return {
            "scope": "company" if owner.is_admin else "self",
            "range_start": since,
            "range_end": until,
            "previous_start": since - span,
            "previous_end": since,
            "timezone": self.timezone,
            "utc_offset": f"UTC{offset[:3]}:{offset[3:]}",
            "generated_at": generated,
            "totals": {key: sum(row[key] for row in current) for key in METRICS},
            "rows": current,
            "previous_rows": list(grouped["previous"].values()),
            "daily": series["current"],
            "previous_daily": series["previous"],
            "calendar": calendar,
            "day_windows": [
                {
                    "day": item["day"],
                    "range_start": left,
                    "range_end": item["range_end"],
                    "previous_start": left - span,
                    "previous_end": item["range_end"] - span,
                }
                for left, item in sorted(bins.items())
                if item["period"] == "current"
            ],
            "quotas": quotas,
            "can_manage_members": owner.is_admin,
            "management_url": "/enterprise/admin?tab=users&usersTab=local"
            if owner.is_admin
            else None,
        }

    def estimates(
        self,
        user: User,
        since: int,
        until: int,
        member_id: int | None = None,
        model: str | None = None,
        day: date | None = None,
        offset: int = 0,
        limit: int = 20,
    ) -> dict[str, Any]:
        owner = self.principal(user)
        if (
            since < 0
            or until <= since
            or until - since > 367 * 86400
            or until > int(time.time()) + 2
            or offset < 0
            or not 1 <= limit <= 100
        ):
            raise invalid_range()
        if not owner.is_admin:
            if member_id is not None and member_id != owner.id:
                raise OctopError.localized(ErrorCode.ENTERPRISE_ACCESS_DENIED)
            member_id = owner.id
        if day is not None:
            left = int(datetime.combine(day, datetime.min.time(), self.zone).timestamp())
            right = int(
                datetime.combine(
                    day + timedelta(days=1), datetime.min.time(), self.zone
                ).timestamp()
            )
            since, until = max(since, left), min(until, right)
        if until <= since:
            return {"total": 0, "rows": []}
        total, rows = self.repo.estimates(since, until, member_id, model, offset, limit)
        names = {u.id: u.label for u in self.server.user_manager.list()}
        for row in rows:
            row["member_name"] = names.get(row["user_id"], str(row["user_id"]))
        return {"total": total, "rows": rows}
