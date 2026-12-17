"""Which pages of the main site the knowledge base keeps.

Measured on dev (2026-12-17) with 147 FAQ questions and 14 evaluation
questions: FAQ and product/service pages filled 92% of the top-5 results.
The sections below were up to half of the corpus but either never reached the
top 5 or pushed official pages down there (a legacy /pc/ page ranked first
for a deposit-rate question, a column first for a card-loan one):

* ``/redirect/``, ``/old/``: "you are leaving for site X in 5 seconds" pages.
* ``/pc/``: the pre-renewal site; its pages either redirect to current ones or
  hold outdated content.
* ``/ces/``: FX market commentary archive (2015-2018).
* ``/column/``: general finance articles, not the bank's own terms.
* Ended campaigns: the latest date a campaign page names (its period, the
  date benefits are paid) more than three months back. The year in the URL
  is when it started, not when it ends: some run for years.
* Announcements of two or more calendar years back: maintenance windows,
  outages, past rate changes. Fraud warnings stay, as people keep asking
  about them.

:func:`skip_reason` decides from the URL alone, so the crawler neither reads
such pages nor keeps what it stored for them. :func:`drop_reason` needs the
page, so the crawler reads it, follows its links, but does not index it.
"""

from __future__ import annotations

import datetime
import re
import unicodedata
from urllib.parse import urlparse

_JST = datetime.timezone(datetime.timedelta(hours=9))
#: The rules apply to the main site only; the FAQ site is kept whole.
_MAIN_HOSTS: frozenset[str] = frozenset({"www.jibunbank.co.jp"})
_SKIPPED_SECTIONS: tuple[str, ...] = ("/redirect/", "/old/", "/pc/", "/ces/", "/column/")
#: A campaign page: a slug under a year (``/campaign/2026/`` itself lists them).
_CAMPAIGN_PATH = re.compile(r"^/campaign/(20\d\d)/(?!(?i:index\.html?)$)(?:(20\d\d)(\d{2}))?[^/]")
#: An open end ("終了日未定"): the campaign runs until further notice.
_OPEN_END = re.compile(r"未定|当面の間|調整中")
_YEAR_MONTH = re.compile(r"(20\d\d|令和\s*\d{1,2})\s*年\s*(\d{1,2})\s*月")
_REIWA_OFFSET = 2018
#: A campaign is kept this many months after the latest date it names.
CAMPAIGN_GRACE_MONTHS = 3
#: Dates further ahead are not a campaign's (a tax note runs to 2037).
_CAMPAIGN_HORIZON_YEARS = 3
_ANNOUNCEMENT_YEAR = re.compile(r"^/announcement/(\d{4})/")
#: The first year in an announcement's text, for those with no year in the path.
_YEAR_IN_TEXT = re.compile(r"(20\d\d)年")
#: How much of the announcement text (after its title) to search for that year.
_DATE_SEARCH_CHARS = 400
#: An announcement dated this many calendar years back or more is dropped
#: (in 2026, those of 2024 and before).
ANNOUNCEMENT_MAX_AGE_YEARS = 2
#: Titles of announcements kept at any age: warnings against fraud. Only the
#: title is searched: the text of many notices mentions passwords or viruses.
_EVERGREEN_TITLE = re.compile(
    r"不審|詐欺|フィッシング|なりすまし|装った|偽|騙|かたり|不正|盗み取|売買は犯罪|パスワードの管理"
)
_TITLE_SITE_SUFFIX = re.compile(r"\s*[|\uff5c].*$")


def _today() -> datetime.date:
    return datetime.datetime.now(_JST).date()


def _main_site_path(url: str) -> str | None:
    parsed = urlparse(url)
    if parsed.hostname not in _MAIN_HOSTS:
        return None
    return parsed.path or "/"


def skip_reason(url: str) -> str | None:
    """Return why ``url`` is out of scope from its URL alone, or None to keep it."""
    path = _main_site_path(url)
    if path is None:
        return None
    for section in _SKIPPED_SECTIONS:
        if path.startswith(section):
            return f"section {section}"
    return None


def _campaign_ended(match: re.Match[str], text: str, today: datetime.date) -> bool:
    """Whether the latest date a campaign page names is past the grace period."""
    # Full-width digits ("２０２７年") read as ASCII ones.
    text = unicodedata.normalize("NFKC", text)
    if _OPEN_END.search(text):
        return False
    # A campaign is assumed to run at least to the end of the year in its URL.
    months = [int(match.group(1)) * 12 + 12]
    if match.group(2) and 1 <= int(match.group(3)) <= 12:
        # The slug starts with when it started (20241015_x): it can only push
        # the end later, as the text may write the end in a form not read here.
        months.append(int(match.group(2)) * 12 + int(match.group(3)))
    horizon = (today.year + _CAMPAIGN_HORIZON_YEARS) * 12 + 12
    for era_year, month in _YEAR_MONTH.findall(text):
        year = _REIWA_OFFSET + int(era_year[2:]) if era_year.startswith("令和") else int(era_year)
        value = year * 12 + int(month)
        if 1 <= int(month) <= 12 and value <= horizon:
            months.append(value)
    return max(months) + CAMPAIGN_GRACE_MONTHS < today.year * 12 + today.month


def _announcement_old(
    match: re.Match[str] | None, title: str, text: str, today: datetime.date
) -> bool:
    if match is None:
        # The text starts with the title, which may name a past year ("2024年分
        # の取引報告書"): look for the date after it.
        heading = _TITLE_SITE_SUFFIX.sub("", title).strip()
        body = text
        for prefix in (title.strip(), heading):
            if prefix and body.startswith(prefix):
                body = body[len(prefix) :]
                break
        match = _YEAR_IN_TEXT.search(body[:_DATE_SEARCH_CHARS])
        if match is None:
            return False
    if int(match.group(1)) > today.year - ANNOUNCEMENT_MAX_AGE_YEARS:
        return False
    return not _EVERGREEN_TITLE.search(title or text[:_DATE_SEARCH_CHARS])


def judged_on_fetch(url: str) -> bool:
    """Whether :func:`drop_reason` may drop ``url``: a dated campaign or an announcement."""
    path = _main_site_path(url)
    return path is not None and (
        _CAMPAIGN_PATH.match(path) is not None or path.startswith("/announcement/")
    )


def drop_reason(url: str, title: str, text: str, today: datetime.date | None = None) -> str | None:
    """Return why a fetched page is not indexed, or None to index it.

    ``text`` is the page's whole text. Judges campaigns (by the latest date
    they name) and announcements (by the year in the path, else the first
    year in the text after the title).
    """
    path = _main_site_path(url)
    if path is None:
        return None
    today = today or _today()
    campaign = _CAMPAIGN_PATH.match(path)
    if campaign:
        return "ended campaign" if _campaign_ended(campaign, text, today) else None
    if path.startswith("/announcement/") and _announcement_old(
        _ANNOUNCEMENT_YEAR.match(path), title, text, today
    ):
        return "old announcement"
    return None
