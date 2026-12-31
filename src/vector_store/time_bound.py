# ruff: noqa: RUF001, RUF002, RUF003  -- Japanese date text uses full-width punctuation
"""Recognize time-bound (campaign) pages and archived pages, and expired periods.

Campaign-like pages live under several paths, not only ``/campaign/``: bank
programs (``/program/``), landing pages (``/landing/``) and fairs (``/fair/``)
are also time-bound. Archived copies of old pages sit under an ``/old/`` path
segment (e.g. ``/program/foreign_deposit_debut/old/201803/``); they describe
offers that are no longer current and are never the right source.

A time-bound page whose stated periods have all ended is dropped from search
results, so the model never sees it. A page with no recognizable period is kept;
the prompt tells the model not to promote a campaign whose period it cannot
confirm.
"""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta, timezone

#: Path fragments of pages that describe time-limited offers.
TIME_BOUND_MARKERS: tuple[str, ...] = ("/campaign/", "/program/", "/landing/", "/fair/")

#: An ``/old/`` path segment (``/old/``, ``/old/201803/``) marks an archived page.
_ARCHIVE = re.compile(r"/old(?:/|$)")

_JST = timezone(timedelta(hours=9))

# A date: 2021年12月1日 / 12月1日 / 2017年2月末 / 2021/12/1, optionally followed by
# a weekday such as (水) or （月・祝） and a time such as 10:00, 午前10時 or
# 23時59分.
_YMD_KANJI = (
    r"(?:(?P<{p}y>\d{{4}})\s*年\s*)?(?P<{p}m>\d{{1,2}})\s*月\s*"
    r"(?:(?P<{p}d>\d{{1,2}})\s*日|(?P<{p}e>末))"
)
# A slash date's day is not followed by another digit, unless that starts a
# time written straight after it (2027/1/3110:00).
_YMD_SLASH = (
    r"(?P<{p}sy>\d{{4}})/(?P<{p}sm>\d{{1,2}})/(?P<{p}sd>\d{{1,2}})"
    r"(?=\D|$|\d{{1,2}}[:：]\d{{2}})"
)
_TIME = (
    r"(?:(?:(?:午前|午後)\s*)?\d{{1,2}}(?:[:：]\d{{2}}|\s*時(?:\s*(?:\d{{1,2}}\s*分|半))?)"
    r"|正午)"
)
#: A bracketed note after a date: a weekday （月・祝）, a time （午前 10時30分）
#: a short remark （予定）, or a footnote mark （※1）, with spaces inside or not
#: （ 月 ）. A remark holds no digit or range mark, so a bracket such as
#: （～12月28日） is not skipped as a note. A remark starts and ends with a
#: non-space, so a run of spaces has one reading.
_NOTE_CHAR = r"[^()（）\s\d０-９～〜~]"
_NOTE = (
    _NOTE_CHAR + r"(?:[^()（）\d０-９～〜~]{{0,6}}" + _NOTE_CHAR + r")?"
    + r"|※\s*\d{{1,2}}"
)
_PAREN = r"[(（]\s*(?:" + _TIME + r"|" + _NOTE + r")\s*[)）]\s*"
_TAIL = r"\s*(?:" + _PAREN + r"){{0,2}}(?:" + _TIME + r"\s*(?:" + _PAREN + r"){{0,2}})?"


def _date_pattern(prefix: str) -> str:
    return (
        "(?:"
        + _YMD_KANJI.format(p=prefix)
        + "|"
        + _YMD_SLASH.format(p=prefix)
        + ")"
        + _TAIL.format()
    )


#: The end may sit in brackets after the start: 2026年11月1日（～12月28日）.
_RANGE = re.compile(
    _date_pattern("a") + r"(?:[(（]\s*)?(?:[～〜~\-－―ー]+|から)\s*" + _date_pattern("b")
)
_UNTIL = re.compile(_date_pattern("c") + r"まで")


#: Dates in a tax note are not offer periods: every deposit page carries the
#: boilerplate 「復興特別所得税…2037年12月31日まで, 20.315％の源泉分離課税」
#: (also written 「2013年1月1日から2037年12月31日まで」), which would otherwise
#: make any old campaign look current. Only that statutory note is matched, so
#: other tax wording (税引後 etc.) next to a real deadline does not hide it.
_TAX_NOTE = re.compile(r"復興特別所得税|源泉分離課税")
#: The surtax runs to a date fixed by law; only that end date is skipped, and only
#: next to the note, so a real offer period written beside the note is kept.
_SURTAX_END = date(2037, 12, 31)
_TAX_NOTE_WINDOW = 60


def _in_tax_note(text: str, match: re.Match[str], end: date) -> bool:
    if end != _SURTAX_END:
        return False
    window = text[max(0, match.start() - _TAX_NOTE_WINDOW) : match.end() + _TAX_NOTE_WINDOW]
    return bool(_TAX_NOTE.search(window))


#: A period that hands readers off to another page is not this page's period: a
#: standing program says 「2026年3月1日～2026年8月31日までに口座開設された
#: お客さまはこちら」, sending earlier customers to the old version. Only this
#: cross-reference is skipped. Broader customer wording (…したお客さま が対象)
#: is how campaigns state their own period, so it still counts, and so does a
#: campaign period followed by a link label such as 「対象となる方はこちら」: the
#: period must qualify the customer (「…までに／に …された方は」), and 「こちら」
#: must be a pointer (「こちらをご確認」), not 「こちらの特典」 or
#: 「こちらからエントリー」 or 「こちらをご確認のうえエントリー」 (a call to
#: action); 「こちらのページをご確認」 is a pointer. Nothing crosses a line break.
_CROSS_REFERENCE = re.compile(
    r"^[ \t\u3000]*(?:まで)?に[^。！？!?\r\n\u2028\u2029]{0,60}?(?:され|し|いただい)た"
    r"[ \t\u3000]*(?:お客さま|方)[ \t\u3000]*は[ \t\u3000、，,]*(?:こちら|以下)"
    r"(?:[ \t\u3000]*の(?:ページ|詳細))?"
    r"(?=[ \t\u3000]*(?:をご?(?:確認|覧|参照)(?!のうえ|の上)|[。\r\n\u2028\u2029]|$))"
)
_CROSS_REFERENCE_WINDOW = 100


def _is_cross_reference(text: str, match: re.Match[str]) -> bool:
    # Start right after the date: the pattern's trailing whitespace may hold the
    # line break that ends the clause.
    start = match.start() + len(match.group(0).rstrip())
    return bool(_CROSS_REFERENCE.search(text[start : start + _CROSS_REFERENCE_WINDOW]))


def today_jst() -> date:
    """Return today's date in Japan Standard Time."""
    return datetime.now(_JST).date()


def is_archive(source_url: str) -> bool:
    """Return True for an archived copy of an old page (an ``/old/`` path segment)."""
    return bool(_ARCHIVE.search(source_url))


def is_time_bound(source_url: str) -> bool:
    """Return True for a campaign, program, landing or fair page."""
    return any(marker in source_url for marker in TIME_BOUND_MARKERS)


#: Day value standing for 「月末」 (the last day of the month).
_MONTH_END = 0


def _parts(match: re.Match[str], prefix: str) -> tuple[int | None, int, int] | None:
    """Return (year or None, month, day); day is ``_MONTH_END`` for 「月末」."""
    if match.group(f"{prefix}m") is not None:
        year = match.group(f"{prefix}y")
        day = match.group(f"{prefix}d")
        return (
            int(year) if year else None,
            int(match.group(f"{prefix}m")),
            int(day) if day else _MONTH_END,
        )
    if match.group(f"{prefix}sm") is not None:
        return (
            int(match.group(f"{prefix}sy")),
            int(match.group(f"{prefix}sm")),
            int(match.group(f"{prefix}sd")),
        )
    return None


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        if day == _MONTH_END:
            day = calendar.monthrange(year, month)[1]
        return date(year, month, day)
    except ValueError:
        return None


def _end_start(match: re.Match[str]) -> int:
    """Return where a range's end date starts in the text."""
    return min(
        match.start(g) for g in ("by", "bm", "bsy") if match.group(g) is not None
    )


def period_end_dates(text: str) -> list[date]:
    """Return the end dates of the periods stated in ``text``.

    Recognizes ranges (``2021年12月1日(水)～2022年1月31日(月)``,
    ``2024年1月5日～3月31日``, ``2025年12月1日から1月31日まで``,
    ``2024/1/5～2024/3/31``) and deadlines (``2025年3月31日まで``,
    ``2017年2月末まで``). A range whose end omits the year takes the start's
    year, or the next year when the end month is earlier than the start month.
    A deadline without a year is ignored, since it cannot be placed in time, and
    so is a range's own end (judged with its range), one in a tax note (see
    ``_TAX_NOTE_WINDOW``) and one that points readers to another page (see
    ``_CROSS_REFERENCE``).
    """
    ends: list[date] = []
    ranges = list(_RANGE.finditer(text))
    for m in ranges:
        start, end = _parts(m, "a"), _parts(m, "b")
        if start is None or end is None:
            continue
        end_year = end[0]
        if end_year is None:
            if start[0] is None:
                continue
            end_year = start[0] + (1 if end[1] < start[1] else 0)
        d = _safe_date(end_year, end[1], end[2])
        if d is not None and not _in_tax_note(text, m, d) and not _is_cross_reference(text, m):
            ends.append(d)
    # A range's end followed by まで (「…から2037年12月31日まで」) is also a
    # deadline match. It belongs to the range: it was judged there, and judged
    # again on its own it would miss a tax note that is near the range's start.
    range_ends = {_end_start(r) for r in ranges}
    for m in _UNTIL.finditer(text):
        if m.start() in range_ends:
            continue
        until = _parts(m, "c")
        if until is None or until[0] is None:
            continue
        d = _safe_date(until[0], until[1], until[2])
        if d is not None and not _in_tax_note(text, m, d) and not _is_cross_reference(text, m):
            ends.append(d)
    return ends


def has_expired(text: str, today: date) -> bool:
    """Return True when ``text`` states at least one period and all have ended.

    Text with no recognizable period is not expired (it cannot be judged).
    """
    ends = period_end_dates(text)
    return bool(ends) and max(ends) < today


def period_start_dates(text: str) -> list[date]:
    """Return the start dates of the ranges ``period_end_dates`` reads.

    A range is skipped by the same rules as for its end (tax note, cross
    reference, no year at all). A start without a year takes the end's year,
    or the year before when the start month is later than the end month.
    """
    starts: list[date] = []
    for m in _RANGE.finditer(text):
        start, end = _parts(m, "a"), _parts(m, "b")
        if start is None or end is None:
            continue
        start_year, end_year = start[0], end[0]
        if end_year is None:
            if start_year is None:
                continue
            end_year = start_year + (1 if end[1] < start[1] else 0)
        if start_year is None:
            start_year = end_year - (1 if start[1] > end[1] else 0)
        end_d = _safe_date(end_year, end[1], end[2])
        start_d = _safe_date(start_year, start[1], start[2])
        if (
            end_d is None
            or start_d is None
            or _in_tax_note(text, m, end_d)
            or _is_cross_reference(text, m)
        ):
            continue
        starts.append(start_d)
    return starts


def is_running(text: str, today: date) -> bool:
    """Return True when ``text`` states a period that has begun and none has ended.

    Stricter than ``not has_expired``: a page whose entry period has ended but
    which states a later payout period is not running, and neither is one
    whose periods all start after ``today``.
    """
    ends = period_end_dates(text)
    if not ends or min(ends) < today:
        return False
    starts = period_start_dates(text)
    return not starts or min(starts) <= today
