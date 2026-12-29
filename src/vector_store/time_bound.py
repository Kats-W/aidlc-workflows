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
# a weekday such as (水) or （月・祝） and a time such as 10:00.
_YMD_KANJI = (
    r"(?:(?P<{p}y>\d{{4}})\s*年\s*)?(?P<{p}m>\d{{1,2}})\s*月\s*"
    r"(?:(?P<{p}d>\d{{1,2}})\s*日|(?P<{p}e>末))"
)
_YMD_SLASH = r"(?P<{p}sy>\d{{4}})/(?P<{p}sm>\d{{1,2}})/(?P<{p}sd>\d{{1,2}})"
_TAIL = r"\s*(?:[(（][^()（）]{{1,6}}[)）])?\s*(?:\d{{1,2}}[:：]\d{{2}})?\s*"


def _date_pattern(prefix: str) -> str:
    return (
        "(?:"
        + _YMD_KANJI.format(p=prefix)
        + "|"
        + _YMD_SLASH.format(p=prefix)
        + ")"
        + _TAIL.format()
    )


_RANGE = re.compile(_date_pattern("a") + r"(?:[～〜~\-－―ー]+|から)\s*" + _date_pattern("b"))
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


def period_end_dates(text: str) -> list[date]:
    """Return the end dates of the periods stated in ``text``.

    Recognizes ranges (``2021年12月1日(水)～2022年1月31日(月)``,
    ``2024年1月5日～3月31日``, ``2025年12月1日から1月31日まで``,
    ``2024/1/5～2024/3/31``) and deadlines (``2025年3月31日まで``,
    ``2017年2月末まで``). A range whose end omits the year takes the start's
    year, or the next year when the end month is earlier than the start month.
    A deadline without a year is ignored, since it cannot be placed in time, and
    so is one in a tax note (see ``_TAX_NOTE_WINDOW``) or one that points readers
    to another page (see ``_CROSS_REFERENCE``).
    """
    ends: list[date] = []
    for m in _RANGE.finditer(text):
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
    for m in _UNTIL.finditer(text):
        until = _parts(m, "c")
        if until is None or until[0] is None:
            continue
        d = _safe_date(until[0], until[1], until[2])
        if d is not None and not _in_tax_note(text, m, d) and not _is_cross_reference(text, m):
            ends.append(d)
    return ends


#: A page for the customers who opened their account in one window:
#: 「本ページは2026年11月1日～2026年11月30日までに当社の口座を開設されたお客さまが
#: 対象となります」. Such a page sits under ``/old/`` once a newer window has its
#: own page, yet it still holds the terms for those customers.
_COHORT = re.compile(
    r"本ページは\s*"
    + _date_pattern("a")
    + r"(?:[～〜~\-－―ー]+|から)\s*"
    + _date_pattern("b")
    + r"(?:まで)?に[^。\r\n]{0,20}?口座を開設されたお客さまが対象"
)
#: How long those customers may still use it: 「口座開設日の翌々月末まで」.
_COHORT_DEADLINE = re.compile(r"口座開設(?:日|月)の(?P<n>翌々|翌)月末まで")
_MONTHS_AFTER = {"翌": 1, "翌々": 2}


def cohort_deadline(text: str) -> date | None:
    """Return the last day the page's account-opening window may still use it.

    For a page that states one opening window (``_COHORT``) and one deadline
    counted from the opening (``_COHORT_DEADLINE``): the end of the month that
    many months after the window's last day. ``None`` when either is missing,
    when the page states more than one window or deadline, or any dated end
    other than the window's (which deadline applies cannot be told), or when a
    date does not exist, so a page is never kept alive on a guess.
    """
    windows = {m.group(0): m for m in _COHORT.finditer(text)}
    offsets = {m.group("n") for m in _COHORT_DEADLINE.finditer(text)}
    if len(windows) != 1 or len(offsets) != 1:
        return None
    window = next(iter(windows.values()))
    start, end = _parts(window, "a"), _parts(window, "b")
    if start is None or end is None:
        return None
    # A stated day of 0 is no date (「月末」 is the only day-less end).
    if any(
        window.group(f"{p}d") is not None and int(window.group(f"{p}d")) == 0
        for p in ("a", "b")
    ):
        return None
    start_year, end_year = start[0], end[0]
    if end_year is None:
        if start_year is None:
            return None
        end_year = start_year + (1 if end[1] < start[1] else 0)
    if start_year is None:
        start_year = end_year - (1 if end[1] < start[1] else 0)
    first = _safe_date(start_year, start[1], start[2])
    last = _safe_date(end_year, end[1], end[2])
    if first is None or last is None or last < first:
        return None
    # Any other dated end on the page (a deposit deadline, another offer)
    # may be the one that applies: the relative deadline is not trusted then.
    if set(period_end_dates(text)) - {last}:
        return None
    months = end_year * 12 + (end[1] - 1) + _MONTHS_AFTER[offsets.pop()]
    return _safe_date(months // 12, months % 12 + 1, _MONTH_END)


def has_expired(text: str, today: date) -> bool:
    """Return True when ``text`` states at least one period and all have ended.

    Text with no recognizable period is not expired (it cannot be judged).
    """
    ends = period_end_dates(text)
    return bool(ends) and max(ends) < today


def archived_page_is_open(text: str, today: date) -> bool:
    """Return True when an archived page is still in use for its customers.

    Only a page for one account-opening window whose deadline has not passed:
    any other archived page stays out, even one with no period stated.
    """
    deadline = cohort_deadline(text)
    return deadline is not None and today <= deadline
