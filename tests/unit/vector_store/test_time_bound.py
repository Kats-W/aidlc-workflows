# ruff: noqa: RUF001  -- Japanese date text uses full-width punctuation
"""Unit tests for :mod:`src.vector_store.time_bound`."""

from __future__ import annotations

from datetime import date

import pytest

from src.vector_store.time_bound import (
    archived_page_is_open,
    cohort_deadline,
    has_expired,
    is_archive,
    is_time_bound,
    period_end_dates,
)

TODAY = date(2026, 12, 13)


@pytest.mark.parametrize(
    ("text", "ends"),
    [
        ("実施期間 2021年12月1日(水)～2022年1月31日(月)", [date(2022, 1, 31)]),
        ("期間：2026年11月1日（日）10:00～2027年1月31日（日）23:59", [date(2027, 1, 31)]),
        ("2024年1月5日～3月31日", [date(2024, 3, 31)]),
        ("2025年11月1日〜2月28日", [date(2026, 2, 28)]),  # end in the next year
        ("2025/12/1~2026/1/31", [date(2026, 1, 31)]),
        ("お申込みは2026年3月31日まで", [date(2026, 3, 31)]),
        ("2025年12月1日から1月31日まで", [date(2026, 1, 31)]),
        ("2017年2月末まで", [date(2017, 2, 28)]),
        ("2024年1月10日～2月末", [date(2024, 2, 29)]),  # leap year
        ("3月31日まで", []),  # no year: cannot be placed in time
        ("12月1日～1月31日", []),
        ("2026年2月30日まで", []),  # invalid date
        ("金利のご案内", []),
    ],
)
def test_period_end_dates(text: str, ends: list[date]) -> None:
    assert period_end_dates(text) == ends


def test_has_expired_only_when_every_period_ended() -> None:
    assert has_expired("2021年12月1日～2022年1月31日", TODAY)
    two_rounds = "2021年12月1日～2022年1月31日 / 第2弾 2026年12月1日～2027年1月31日"
    assert not has_expired(two_rounds, TODAY)
    assert not has_expired("2026年12月13日まで", TODAY)  # ends today: still running
    assert not has_expired("期間の記載なし", TODAY)


def test_is_archive() -> None:
    assert is_archive("https://x/program/foreign_deposit_debut/old/201803/")
    assert is_archive("https://x/old/redirect/pcRedirect16.html")
    assert is_archive("http://x/announcement/old")
    assert not is_archive("https://x/products/gold/")
    assert not is_archive("https://x/column/older-customers/")


def test_is_time_bound() -> None:
    for url in ("https://x/campaign/2026/a/", "https://x/program/a/", "https://x/pc/landing/a/", "https://x/fair/a/"):
        assert is_time_bound(url)
    assert not is_time_bound("https://x/products/yen_deposit/")


def test_tax_note_deadline_is_not_an_offer_period() -> None:
    # Boilerplate on every deposit page; it must not make an old offer current.
    text = (
        "実施期間 2012年12月1日～2013年1月31日 利息には「復興特別所得税」が課されることで、"
        "2037年12月31日まで、20.315％の源泉分離課税が適用されます。"
    )
    assert period_end_dates(text) == [date(2013, 1, 31)]
    assert has_expired(text, TODAY)


def test_tax_note_range_is_not_an_offer_period() -> None:
    text = (
        "実施期間 2020年1月1日～2020年2月1日 2013年1月1日から2037年12月31日まで"
        "の利息には復興特別所得税が課されます。"
    )
    assert period_end_dates(text) == [date(2020, 2, 1)]


def test_other_tax_wording_does_not_hide_a_deadline() -> None:
    assert period_end_dates("申込期限は2025年3月31日まで。税引後の金利です。") == [
        date(2025, 3, 31)
    ]


def test_period_pointing_to_another_page_is_not_this_pages_period() -> None:
    # /program/20250301_debut/: the old period sends earlier customers elsewhere.
    text = (
        "本ページは2026年9月1日以降に当社の口座を開設されたお客さまが対象となります。"
        "2026年3月1日～2026年8月31日までに口座開設されたお客さまはこちらをご確認ください。"
    )
    assert period_end_dates(text) == []
    assert not has_expired(text, TODAY)


@pytest.mark.parametrize(
    "text",
    [
        # Campaigns state their own period as who qualifies: it still counts.
        "このキャンペーンは、2012年10月1日〜2013年1月31日までに口座を開設したお客さまが対象となります",
        "キャンペーン期間 2016年8月1日（月）～2016年10月31日（月） 新規で口座を開設されたお客さま",
        "2025年6月1日（日）～2026年6月14日（日）に口座振替による引落としがないこと",
    ],
)
def test_customer_wording_without_a_cross_reference_still_counts(text: str) -> None:
    assert period_end_dates(text)
    assert has_expired(text, TODAY)


@pytest.mark.parametrize(
    "tail",
    [
        "までに口座開設されたお客さまはこちらをご確認ください。",
        "までに口座開設されたお客さまは こちら",  # a link split off by the crawler
        "までに口座開設されたお客さまは、こちらをご確認ください。",
        "までに口座開設されたお客さまはこちらのページをご確認ください。",
        "に新規でauじぶん銀行の口座を開設された方は以下をご確認ください。",
        # A long qualifier (about 50 characters) before the hand-off.
        "までに今回auじぶん銀行アプリまたはインターネットバンキングから円普通預金口座を"
        "新規で開設されたお客さまはこちら",
    ],
)
def test_cross_reference_wordings(tail: str) -> None:
    assert period_end_dates("2026年3月1日～2026年8月31日" + tail) == []


@pytest.mark.parametrize(
    "text",
    [
        # A campaign period followed by a link label is the campaign's own period.
        "キャンペーン期間：2025年10月1日～2025年12月31日 対象となる方はこちら",
        "2025年10月1日～2025年12月31日！ 口座開設がまだの方はこちら",
        # 「こちら」「以下」 that is not a link: the campaign's own period.
        "2025年10月1日～2025年12月31日までにお申込みいただいた方はこちらの特典の対象となります",
        "2025年10月1日～2025年12月31日までにお申込みいただいた方は以下の特典の対象となります",
        # The same with a space left by a split <span>.
        "2025年10月1日～2025年12月31日までにお申込みいただいた方はこちら の特典の対象となります",
        "2025年10月1日～2025年12月31日までにお申込みいただいた方は以下\u3000の特典の対象となります",
        # A call to action is the campaign's own deadline, not a hand-off.
        "2025年10月1日～2025年12月31日までに口座を開設された方はこちらからエントリーしてください",
        # The qualifier is on the next line: not attached to this period.
        "2025年10月1日～2025年12月31日\nにお申込みいただいた方はこちらをご確認ください",
        "2025年10月1日～2025年12月31日までに口座を開設された方は"
        "こちらをご確認のうえエントリーしてください",
        "2025年10月1日～2025年12月31日まで\rにお申込みいただいた方はこちらをご確認ください",
        "2025年10月1日～2025年12月31日まで\u2028にお申込みいただいた方はこちらをご確認ください",
    ],
)
def test_link_label_after_a_campaign_period_does_not_hide_it(text: str) -> None:
    # A period ending in まで is read as both a range and a deadline: compare as a set.
    assert set(period_end_dates(text)) == {date(2025, 12, 31)}
    assert has_expired(text, TODAY)


def test_cross_reference_must_follow_the_period_in_the_same_sentence() -> None:
    text = (
        "キャンペーン期間：2026年8月3日～2026年9月30日\n"
        "以前に口座を開設されたお客さまはこちら"
    )
    assert period_end_dates(text) == [date(2026, 9, 30)]


_WINDOW = (
    "本ページは2026年11月1日～2026年11月30日までに当社の口座を開設されたお客さまが対象となります。"
)


@pytest.mark.parametrize(
    ("text", "deadline"),
    [
        (_WINDOW + " 口座開設日から、口座開設日の翌々月末まで", date(2027, 1, 31)),
        (_WINDOW + " 口座開設月の翌月末まで", date(2026, 12, 31)),
        (
            "本ページは2026年9月1日～2026年10月31日までに当社の口座を開設されたお客さまが"
            "対象となります。 口座開設日の翌々月末まで",
            date(2026, 12, 31),
        ),
        # Either half missing: no deadline is guessed.
        (_WINDOW, None),
        ("口座開設日の翌々月末まで", None),
        # The live page points earlier customers elsewhere; that is not its window.
        (
            "本ページは2026年12月1日以降に当社の口座を開設されたお客さまが対象となります。 "
            "口座開設日の翌々月末まで",
            None,
        ),
        # Two deadlines on one page: which one is this window's cannot be told.
        (_WINDOW + " 別特典は口座開設日の翌々月末まで。本特典は口座開設月の翌月末まで", None),
        # Two windows: neither is guessed.
        (
            "本ページは2026年10月1日～2026年10月31日までに当社の口座を開設されたお客さまが"
            "対象となります。本ページは2026年11月1日～2026年11月30日までに当社の口座を"
            "開設されたお客さまが対象となります。 口座開設日の翌々月末まで",
            None,
        ),
        # A date that does not exist, or a window that ends before it starts.
        (_WINDOW.replace("11月30日", "11月31日") + " 口座開設日の翌々月末まで", None),
        (_WINDOW.replace("11月30日", "13月1日") + " 口座開設日の翌々月末まで", None),
        (_WINDOW.replace("2026年11月1日", "2026年12月1日") + " 口座開設日の翌々月末まで", None),
        # Another dated end on the page may be the deadline that applies.
        (
            _WINDOW + " 本商品の預入れは2026年12月31日まで。別商品の特典は口座開設日の翌々月末まで",
            None,
        ),
        # A day of 0, or a window starting at a month's end after it ends.
        (_WINDOW.replace("11月30日", "11月0日") + " 口座開設日の翌々月末まで", None),
        (
            _WINDOW.replace("2026年11月1日", "2026年11月末").replace("11月30日", "11月15日")
            + " 口座開設日の翌々月末まで",
            None,
        ),
        # The deadline phrase repeated with the same offset is still one deadline.
        (
            _WINDOW + " 口座開設日の翌々月末まで。口座開設日の翌々月末までにお預入れください",
            date(2027, 1, 31),
        ),
    ],
)
def test_cohort_deadline(text: str, deadline: date | None) -> None:
    assert cohort_deadline(text) == deadline


def test_archived_opening_window_page_is_open_until_its_deadline() -> None:
    text = _WINDOW + " 口座開設日の翌々月末まで"
    # The window itself ended on 2026-11-30, but its customers may use it to 2027-01-31.
    assert archived_page_is_open(text, date(2026, 12, 29))
    assert archived_page_is_open(text, date(2027, 1, 31))
    assert not archived_page_is_open(text, date(2027, 2, 1))
    assert not archived_page_is_open("2026年11月1日～2027年3月31日", date(2026, 12, 29))


def test_live_page_is_not_extended_by_an_opening_window_deadline() -> None:
    # Only an archived page is kept past its window; a live page ends with its periods.
    assert has_expired(_WINDOW + " 口座開設日の翌々月末まで", date(2026, 12, 29))
