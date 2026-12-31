# ruff: noqa: RUF001  -- Japanese date text uses full-width punctuation
"""Unit tests for :mod:`src.vector_store.time_bound`."""

from __future__ import annotations

from datetime import date

import pytest

from src.vector_store.time_bound import (
    has_expired,
    is_archive,
    is_running,
    is_time_bound,
    period_end_dates,
    period_start_dates,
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


def test_is_running_needs_every_period_still_open() -> None:
    today = date(2026, 12, 29)
    assert is_running("2026年12月1日（火）～2027年2月28日（日）", today)
    # Entry closed, payout period ongoing.
    assert not is_running("2024年10月15日～2024年12月31日 2025年1月1日～2027年12月31日", today)
    assert not is_running("期間の記載なし", today)
    # The last day still counts as running.
    assert is_running("2026年12月1日～2026年12月29日", today)
    # Not begun yet.
    assert not is_running("2027年2月1日（月）～2027年3月31日（水）", today)
    # A deadline alone states no start.
    assert is_running("エントリーは2027年1月31日まで", today)
    # The start's year comes from the end.
    assert not is_running("2月1日～2027年3月31日", today)
    assert is_running("12月1日～2027年1月31日", today)
    # The statutory tax note is not the campaign's period.
    assert not is_running(
        "2027年2月1日～2027年3月31日 ※復興特別所得税 2013年1月1日から2037年12月31日まで"
        "20.315％の源泉分離課税",
        today,
    )


@pytest.mark.parametrize(
    ("text", "running"),
    [
        # A clock time between a date and the range mark.
        ("2027年2月1日（月）午前10時～2027年3月31日（水）まで", False),
        ("2026年12月1日（火）10時～2027年1月31日（日）23時59分", True),
        ("2026年12月1日（火）午後3時30分～2027年1月31日（日）正午まで", True),
        ("2027年2月1日 10:00～2027年3月31日 23:59", False),
        ("2027年2月1日（月）午前10時半～2027年3月31日（水）まで", False),
        ("2027年2月1日（月）（午前10時）～2027年3月31日（水）まで", False),
        ("2027年2月1日（月）午前10時（予定）～2027年3月31日（水）まで", False),
        ("2027年2月1日（月）（午前 10時30分）～2027年3月31日まで", False),
        ("2027年2月1日（月）午前10時（予定）（日本時間）～2027年3月31日まで", False),
        # Spaces in the weekday's brackets: what the crawler makes of <span>月</span>.
        ("2027年2月1日（ 月 ）～2027年3月31日まで", False),
        ("2027年2月1日（※1）～2027年3月31日まで", False),
    ],
)
def test_is_running_reads_a_range_with_clock_times(text: str, running: bool) -> None:
    assert is_running(text, date(2026, 12, 29)) is running


def test_a_range_written_with_clock_times_gives_its_start() -> None:
    text = "2027年2月1日（月）午前10時～2027年3月31日（水）まで"
    assert period_start_dates(text) == [date(2027, 2, 1)]
    assert period_end_dates(text) == [date(2027, 3, 31)]


def test_a_range_end_is_not_read_again_as_a_deadline() -> None:
    # The tax note is near the range's start but farther than the window from
    # its 「…まで」: judged on its own, the end looked like a campaign deadline.
    filler = "あ" * 51
    text = f"※復興特別所得税{filler}2013年1月1日から2037年12月31日まで"
    assert period_end_dates(text) == []
    assert not is_running(text, date(2026, 12, 29))
    # A deadline outside any range is still read.
    assert period_end_dates("エントリーは2027年1月31日まで") == [date(2027, 1, 31)]


def test_a_deadline_on_another_date_than_the_range_end_is_still_read() -> None:
    # Only a deadline on the range's own end date belongs to the range.
    text = "2026年12月1日～2026年12月20日 エントリーは2026年12月10日まで"
    assert sorted(period_end_dates(text)) == [date(2026, 12, 10), date(2026, 12, 20)]
    # A range end and its まで are one date token, read once: 「2027/1/12:00」 is
    # not also read as a separate deadline of 1月1日.
    assert period_end_dates("2027/1/1～2027/1/12:00まで") == [date(2027, 1, 12)]


def test_an_end_in_brackets_after_the_start_is_read() -> None:
    text = "2026年11月1日（～12月28日）まで。事前エントリーは2026年10月31日まで。"
    assert sorted(period_end_dates(text)) == [date(2026, 10, 31), date(2026, 12, 28)]
    assert not has_expired(text, date(2026, 12, 13))


def test_a_time_written_straight_after_a_slash_date() -> None:
    text = "2027/1/3110:00～2027/2/28まで"
    assert period_start_dates(text) == [date(2027, 1, 31)]
    assert not is_running(text, date(2026, 12, 13))


def test_a_long_run_of_spaces_in_brackets_is_read_quickly() -> None:
    import time

    p = "（" + " " * 32 + "10時）"
    started = time.perf_counter()
    period_end_dates("2026年1月1日" + p * 2 + "正午" + p * 2 + "対象外")
    assert time.perf_counter() - started < 0.5
