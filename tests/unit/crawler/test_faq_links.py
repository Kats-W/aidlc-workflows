"""Unit tests for :mod:`src.crawler.faq_links`."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

from src.crawler.faq_links import FaqLinkLog, FaqLinkLogStore, format_report, send_report

_FAQ = "https://help.jibunbank.co.jp/faq_detail.html?id="
_PAGE = "https://www.jibunbank.co.jp/jibunplus/welcome/"


def test_dead_links_are_links_to_missing_ids_from_pages_shown() -> None:
    log = FaqLinkLog()
    log.add_link(f"{_FAQ}1", _PAGE, "")
    log.add_link(f"{_FAQ}1", _PAGE, "  こちら\n ")  # a later text fills an empty one
    log.add_link(f"{_FAQ}1", f"{_FAQ}3", "x")  # from a page itself missing
    log.add_link(f"{_FAQ}2", _PAGE, "ok")
    log.missing |= {f"{_FAQ}1", f"{_FAQ}3"}
    assert log.dead_links() == [(f"{_FAQ}1", _PAGE, "こちら")]


def test_link_log_round_trips_through_json() -> None:
    log = FaqLinkLog()
    log.add_link(f"{_FAQ}1", _PAGE, "t" * 200)
    log.missing.add(f"{_FAQ}1")
    back = FaqLinkLog.from_json(log.to_json())
    assert back.links == {f"{_FAQ}1": {_PAGE: "t" * 80}}
    assert back.missing == {f"{_FAQ}1"}


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code}}, "GetObject")


async def test_store_starts_empty_when_the_log_is_absent_unreadable_or_corrupt() -> None:
    body = MagicMock(read=MagicMock(return_value=b"{not json"))
    clients = [
        MagicMock(get_object=MagicMock(side_effect=_client_error("NoSuchKey"))),
        MagicMock(get_object=MagicMock(side_effect=_client_error("SlowDown"))),
        MagicMock(get_object=MagicMock(return_value={"Body": body})),
    ]
    for client in clients:
        for expected in (True, False):
            log = await FaqLinkLogStore("b", client).load(expected=expected)
            assert not log.links and not log.missing
            # Mid-cycle, an empty log means earlier invocations' links are lost.
            assert log.incomplete is expected


async def test_store_keeps_the_incomplete_mark_across_invocations() -> None:
    log = FaqLinkLog()
    log.incomplete = True
    body = MagicMock(read=MagicMock(return_value=log.to_json()))
    client = MagicMock(get_object=MagicMock(return_value={"Body": body}))
    assert (await FaqLinkLogStore("b", client).load(expected=True)).incomplete


async def test_store_saves_and_a_failed_save_does_not_raise() -> None:
    log = FaqLinkLog()
    log.missing.add(f"{_FAQ}1")
    client = MagicMock()
    await FaqLinkLogStore("b", client).save(log)
    assert json.loads(client.put_object.call_args.kwargs["Body"])["missing"] == [f"{_FAQ}1"]
    client.put_object.side_effect = _client_error("AccessDenied")
    await FaqLinkLogStore("b", client).save(log)


def test_report_lists_each_dead_link_under_its_faq() -> None:
    dead = [(f"{_FAQ}1", _PAGE, "こちら"), (f"{_FAQ}1", f"{_PAGE}a/", ""), (f"{_FAQ}2", _PAGE, "t")]
    subject, message = format_report(dead, "dev")
    assert subject == "[dev] 切れた FAQ リンク 3 件 (FAQ 2 件)"
    assert message.index(f"■ {_FAQ}1") < message.index(f"{_PAGE}a/") < message.index(f"■ {_FAQ}2")
    assert "リンクの文言: (文言なし)" in message
    assert "漏れがあるかもしれません" not in message
    assert "漏れがあるかもしれません" in format_report(dead, "dev", incomplete=True)[1]


def test_a_long_report_is_cut() -> None:
    dead = [(f"{_FAQ}{i}", f"{_PAGE}{i}/", "x" * 80) for i in range(2000)]
    _, message = format_report(dead, "dev")
    assert len(message) < 61_000 and message.endswith("(以下省略)")


def test_report_is_sent_to_the_topic(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    dead = [(f"{_FAQ}1", _PAGE, "t")]
    monkeypatch.delenv("CRAWLER_REPORT_TOPIC_ARN", raising=False)
    assert send_report(dead) is False
    monkeypatch.setenv("CRAWLER_REPORT_TOPIC_ARN", "arn:topic")
    monkeypatch.setenv("ENV_NAME", "dev")
    sns = MagicMock()
    with patch("src.crawler.faq_links.boto3.client", return_value=sns):
        assert send_report(dead) is True
        kwargs = sns.publish.call_args.kwargs
        assert kwargs["TopicArn"] == "arn:topic" and len(kwargs["Subject"]) < 100
        sns.publish.side_effect = RuntimeError("down")
        with patch("src.crawler.faq_links.logger") as logger:
            assert send_report(dead) is False
        # Not sent: every link is in the ERROR log, as the cycle clears its record.
        assert logger.error.call_args.kwargs["extra"]["links"] == [list(dead[0])]
