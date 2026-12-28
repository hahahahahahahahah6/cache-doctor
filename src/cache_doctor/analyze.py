"""Parse semantic-cache event logs and compute health metrics.

Log format: JSONL, one event per line. Fields (all except ``prompt``
optional)::

    {
      "ts": "2026-10-11T01:00:00Z",   # ISO-8601 timestamp
      "prompt": "What is the capital of France?",
      "cache_key": "9f3a...",
      "hit": true,                    # served from cache?
      "similarity": 0.93,             # similarity score of the hit, if any
      "threshold": 0.90,              # configured similarity threshold
      "ttl_seconds": 3600,
      "cache_age_seconds": 1200,      # age of the entry served (hits only)
      "miss_reason": "no_key",        # "no_key" | "expired" | "low_similarity"
      "flag_wrong": false             # ground truth: the hit was a false positive
    }

Everything is stdlib-only.
"""

from __future__ import annotations

import json
import math
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any

MISS_REASONS = ("no_key", "expired", "low_similarity")
BORDERLINE_MARGIN = 0.05  # hits within +margin of threshold are "borderline"
STALE_FRACTION = 0.9      # hits served past 90% of TTL are "stale"

_WS_RE = re.compile(r"\s+")


def norm_prompt(prompt: str) -> str:
    """Canonical prompt form used for key-fragmentation detection."""
    if not isinstance(prompt, str):
        return ""
    value = unicodedata.normalize("NFC", prompt)
    value = value.translate(dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff")))
    value = _WS_RE.sub(" ", value.casefold()).strip()
    while value and unicodedata.category(value[0]).startswith("P"):
        value = value[1:].lstrip()
    while value and unicodedata.category(value[-1]).startswith("P"):
        value = value[:-1].rstrip()
    return value


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, OverflowError):
        return None


def _bounded(value: Any, low: float, high: float) -> float | None:
    number = _number(value)
    return number if number is not None and low <= number <= high else None


def _boolean(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    return isinstance(value, str) and value.strip().casefold() in ("true", "yes", "1")


def _parse_ts(value: Any) -> datetime | None:
    number = _number(value)
    if number is not None:
        try:
            return datetime.fromtimestamp(number / 1000 if number > 1e11 else number, timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result.astimezone(timezone.utc) if result.tzinfo is not None else result
    except (ValueError, OverflowError):
        return None


def _reject_constant(value: str) -> None:
    raise ValueError("invalid JSON constant " + value)


def parse_log(path: str) -> list[dict]:
    """Read JSONL or a JSON array of cache events."""
    if path == "-":
        content = sys.stdin.read().lstrip("\ufeff")
    else:
        with open(path, "r", encoding="utf-8-sig") as fh:
            content = fh.read()
    if content.lstrip().startswith("["):
        try:
            obj = json.loads(content, parse_constant=_reject_constant)
        except json.JSONDecodeError as exc:
            raise ValueError(f"line {exc.lineno}: invalid JSON ({exc.msg})") from exc
        except ValueError as exc:
            raise ValueError(f"invalid JSON array: {exc}") from exc
        if not all(isinstance(item, dict) for item in obj):
            raise ValueError("expected JSON objects in array")
        return obj
    events = []
    for lineno, line in enumerate(content.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line, parse_constant=_reject_constant)
        except json.JSONDecodeError as exc:
            raise ValueError(f"line {lineno}: invalid JSON ({exc.msg})") from exc
        except ValueError as exc:
            raise ValueError(f"line {lineno}: {exc}") from exc
        if not isinstance(obj, dict):
            raise ValueError(f"line {lineno}: expected a JSON object")
        events.append(obj)
    return events


def _bucket_hour(ts: datetime | None) -> str:
    return ts.strftime("%Y-%m-%dT%H:00") if ts else "unknown"


def compute_metrics(events: list[dict]) -> dict:
    """Compute the full health-metrics dict for a list of cache events."""
    total = len(events)
    hits = [e for e in events if _boolean(e.get("hit"))]
    misses = [e for e in events if not _boolean(e.get("hit"))]
    hit_count = len(hits)
    miss_count = len(misses)

    miss_reasons: Counter = Counter()
    for e in misses:
        reason = e.get("miss_reason")
        miss_reasons[reason if isinstance(reason, str) and reason in MISS_REASONS else "unknown"] += 1

    thresholds = [v for e in events
                  for v in [_bounded(e.get("threshold"), 0, 1)] if v is not None]
    threshold = sorted(thresholds)[len(thresholds) // 2] if thresholds else 0.9

    def similarity(e):
        return _bounded(e.get("similarity"), -1, 1)

    def event_threshold(e):
        value = _bounded(e.get("threshold"), 0, 1)
        return threshold if value is None else value

    hit_sims = [v for e in hits for v in [similarity(e)] if v is not None]
    miss_sims = [v for e in misses for v in [similarity(e)] if v is not None]
    borderline_hits = [e for e in hits if similarity(e) is not None
                       and event_threshold(e) <= similarity(e) < event_threshold(e) + BORDERLINE_MARGIN]
    wrong_hits = [e for e in hits if _boolean(e.get("flag_wrong"))]

    # Key fragmentation: the same normalized prompt stored under many keys.
    by_prompt: dict[str, set] = defaultdict(set)
    for e in events:
        p = e.get("prompt")
        k = e.get("cache_key")
        if isinstance(p, str) and norm_prompt(p) and k:
            by_prompt[norm_prompt(p)].add(str(k))
    frag_groups = {p: sorted(keys) for p, keys in by_prompt.items()
                   if len(keys) > 1}
    frag_requests = sum(1 for e in events
                        if isinstance(e.get("prompt"), str) and e.get("prompt") and e.get("cache_key")
                        and norm_prompt(e["prompt"]) in frag_groups)

    # Stale serving: hits from entries that were nearly expired.
    stale_hits = [e for e in hits
                  for age, ttl in [(_number(e.get("cache_age_seconds")), _number(e.get("ttl_seconds")))]
                  if age is not None and ttl is not None and age >= 0 and ttl > 0
                  and age >= STALE_FRACTION * ttl]

    # Rolling hit rate per hour (chronological).
    buckets: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for e in events:
        b = _bucket_hour(_parse_ts(e.get("ts")))
        buckets[b][0] += 1
        buckets[b][1] += 1 if _boolean(e.get("hit")) else 0
    rolling = {b: round(h / t, 4) for b, (t, h) in sorted(buckets.items(), key=lambda item: (item[0] == "unknown", item[0]))}

    # Near misses: misses whose best similarity almost reached the threshold.
    near_misses = [e for e in misses if similarity(e) is not None
                   and event_threshold(e) - BORDERLINE_MARGIN <= similarity(e) < event_threshold(e)]

    expired_misses = miss_reasons.get("expired", 0)

    def _pctl(values: list[float], q: float) -> float | None:
        if not values:
            return None
        s = sorted(values)
        return round(s[min(len(s) - 1, int(q * len(s)))], 4)

    return {
        "total": total,
        "hits": hit_count,
        "misses": miss_count,
        "hit_rate": round(hit_count / total, 4) if total else 0.0,
        "miss_reasons": dict(miss_reasons),
        "expired_misses": expired_misses,
        "expired_miss_share": round(expired_misses / miss_count, 4) if miss_count else 0.0,
        "threshold": round(threshold, 4),
        "borderline_hits": len(borderline_hits),
        "borderline_share": round(len(borderline_hits) / hit_count, 4) if hit_count else 0.0,
        "wrong_hits": len(wrong_hits),
        "near_misses": len(near_misses),
        "near_miss_share": round(len(near_misses) / miss_count, 4) if miss_count else 0.0,
        "frag_groups": len(frag_groups),
        "frag_requests": frag_requests,
        "frag_share": round(frag_requests / total, 4) if total else 0.0,
        "stale_hits": len(stale_hits),
        "stale_share": round(len(stale_hits) / hit_count, 4) if hit_count else 0.0,
        "avg_sim_hit": round(sum(hit_sims) / len(hit_sims), 4) if hit_sims else None,
        "p10_sim_hit": _pctl(hit_sims, 0.10),
        "avg_sim_miss": round(sum(miss_sims) / len(miss_sims), 4) if miss_sims else None,
        "rolling_hourly": rolling,
        "events_analyzed": total,
    }
