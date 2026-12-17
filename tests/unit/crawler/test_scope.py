"""Unit tests for :mod:`src.crawler.scope`."""

from __future__ import annotations

import datetime

import pytest

from src.crawler.scope import drop_reason, skip_reason

BASE = "https://www.jibunbank.co.jp"
TODAY = datetime.date(2026, 12, 17)


@pytest.mark.parametrize(
    "path",
    [
        "/redirect/jcb_04.html",
        "/old/redirect/x.html",
        "/pc/a/",
        "/ces/archive/2016/11/",
        "/column/article/1/",
    ],
)
def test_skipped_sections(path: str) -> None:
    assert skip_reason(BASE + path) is not None


@pytest.mark.parametrize(
    "url",
    [
        f"{BASE}/",
        f"{BASE}",
        f"{BASE}/products/card_loan/",
        f"{BASE}/campaign/2026/x/",
        f"{BASE}/campaign/",
        f"{BASE}/columns/",
        f"{BASE}/announcement/2016/",
        "https://help.jibunbank.co.jp/column/x",
        "https://help.jibunbank.co.jp/faq_detail.html?id=1",
    ],
)
def test_kept_urls(url: str) -> None:
    assert skip_reason(url) is None


CAMPAIGN = f"{BASE}/campaign/2024/20241015_cashback/"


@pytest.mark.parametrize(
    ("url", "text", "dropped"),
    [
        # Started in 2024 but runs to the end of 2027.
        (CAMPAIGN, "期間 2024年10月15日 から 2027年12月31日", False),
        (CAMPAIGN, "期間 2024年10月15日 から 2026年8月31日", True),
        # Benefits paid in 2026-10: kept through 2027-01.
        (CAMPAIGN, "期間 2024年10月 から 2026年3月 特典は2026年10月末に付与", False),
        # A far-future date (a tax note) does not keep it.
        (CAMPAIGN, "2024年12月まで。復興特別所得税は2037年12月31日まで", True),
        # No dates in the text: the start month in the URL, plus the grace period.
        (f"{BASE}/campaign/2026/20260915_x/", "本文", False),
        (f"{BASE}/campaign/2026/20260815_x/", "本文", False),
        (f"{BASE}/campaign/2026/20241015_x/", "本文", False),
        (f"{BASE}/campaign/2025/20250815_x/", "本文", True),
        (f"{BASE}/campaign/2025/20260915_x/", "本文", False),
        (f"{BASE}/campaign/2025/20260815_x/", "本文", True),
        (f"{BASE}/campaign/2025/30000101_x/", "本文", True),
        (f"{BASE}/campaign/2015/index.html", "本文", False),
        (CAMPAIGN, "終了時期は調整中です", False),
        # "相当分" is not "当分", nor "決まり次第" an open end.
        (CAMPAIGN, "2024年12月まで。金利1ヶ月相当分をプレゼント", True),
        (CAMPAIGN, "2024年12月まで。追加受付は決まり次第お知らせします", True),
        (CAMPAIGN, "2023年4月1日から当面の間", False),
        (CAMPAIGN, "令和9年3月31日まで", False),
        (CAMPAIGN, "令和8年3月31日まで", True),
        (CAMPAIGN, "\uff12\uff10\uff12\uff17年\uff13月まで", False),
        (CAMPAIGN, "2027 年3 月まで", False),
        (f"{BASE}/campaign/1001/x/", "本文", False),
        (f"{BASE}/campaign/2015/INDEX.HTML", "本文", False),
        # No date anywhere: kept through March of the next year.
        (f"{BASE}/campaign/2026/x/", "エントリー期間 12月1日から12月31日", False),
        (f"{BASE}/campaign/2025/x/", "本文", True),
        (CAMPAIGN, "2024年10月1日から終了日未定", False),
        (f"{BASE}/campaign/2015/", "本文", False),
        (f"{BASE}/campaign/2026/202609_x/", "本文", False),
        (f"{BASE}/campaign/2025/202608_x/", "本文", True),
        (f"{BASE}/campaign/2025/202609_x/", "本文", False),
        (f"{BASE}/campaign/2025/20271399_x/", "本文", True),
        (f"{BASE}/campaign/2025/20270000_x/", "本文", True),
        # Dates up to the end of three years ahead count; later ones do not.
        (CAMPAIGN, "2029年12月まで", False),
        (CAMPAIGN, "2030年1月まで", True),
        (f"{BASE}/campaign/", "2015年1月", False),
        (f"{BASE}/campaign/closed/", "2015年1月", False),
        ("https://help.jibunbank.co.jp/campaign/2015/x/", "2015年1月", False),
    ],
)
def test_campaigns_are_dropped_three_months_after_the_last_date_they_name(
    url: str, text: str, dropped: bool
) -> None:
    assert (drop_reason(url, "t", text, TODAY) == "ended campaign") is dropped


ANNOUNCE = f"{BASE}/announcement/important/detail/abc/index.html"


@pytest.mark.parametrize(
    ("url", "title", "text", "dropped"),
    [
        (f"{BASE}/announcement/2016/0401.html", "金利変更", "", True),
        (f"{BASE}/announcement/2025/0401.html", "金利変更", "", False),
        (f"{BASE}/announcement/2024/0401.html", "金利変更", "", True),
        (ANNOUNCE, "メンテナンス", "2019年4月1日 メンテナンスを行います", True),
        (ANNOUNCE, "メンテナンス", "2026年4月1日 メンテナンスを行います", False),
        (ANNOUNCE, "お知らせ", "日付のない本文", False),
        (ANNOUNCE, "当行を装った不審なSMSにご注意ください", "2018年1月1日", False),
        (ANNOUNCE, "", "2018年1月1日 フィッシング詐欺にご注意", False),
        (ANNOUNCE, "不正なポップアップ画面で情報を盗み取る犯罪にご注意ください", "2016年", False),
        (ANNOUNCE, "暗証番号やログインパスワードの管理についてのお願い", "2016年", False),
        (ANNOUNCE, "預金口座の売買は犯罪です。", "2016年", False),
        (ANNOUNCE, "【障害・復旧済】SMSワンタイムパスワード配信遅延について", "2019年", True),
        (ANNOUNCE, "新型コロナウイルス感染症対策に伴う営業体制", "2020年", True),
        (ANNOUNCE, "メンテナンス", "2019年 不審なメールにご注意", True),
        # A past year in the title is not the date of the notice.
        (
            ANNOUNCE,
            "2024年分年間取引報告書の交付について | auじぶん銀行",
            "2024年分年間取引報告書の交付について 2026 2025 過去のお知らせ一覧 2025年12月1日",
            False,
        ),
        (
            ANNOUNCE,
            "取引報告書\uff5c2024年分の交付 | auじぶん銀行",
            "取引報告書\uff5c2024年分の交付 | auじぶん銀行 2025年12月1日",
            False,
        ),
        (ANNOUNCE, "メンテナンス", "x" * 400 + "2019年", False),
        (f"{BASE}/products/2016/", "x", "2016年", False),
        ("https://help.jibunbank.co.jp/announcement/2016/", "x", "", False),
    ],
)
def test_old_announcements_are_dropped_except_fraud_warnings(
    url: str, title: str, text: str, dropped: bool
) -> None:
    assert (drop_reason(url, title, text, TODAY) is not None) is dropped


def test_today_defaults_to_now() -> None:
    assert drop_reason(f"{BASE}/campaign/2000/x/", "t", "") == "ended campaign"
    assert drop_reason(f"{BASE}/campaign/2999/x/", "t", "") is None


@pytest.mark.parametrize(
    ("url", "judged"),
    [
        (f"{BASE}/campaign/2019/x/", True),
        (f"{BASE}/campaign/2019/", False),
        (f"{BASE}/announcement/important/detail/a/index.html", True),
        (f"{BASE}/campaign/", False),
        (f"{BASE}/products/", False),
        ("https://help.jibunbank.co.jp/announcement/x", False),
    ],
)
def test_judged_on_fetch(url: str, judged: bool) -> None:
    from src.crawler.scope import judged_on_fetch

    assert judged_on_fetch(url) is judged
