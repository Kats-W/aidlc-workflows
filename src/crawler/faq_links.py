"""Find links to FAQ articles that no longer exist, and report them once per crawl cycle.

The crawl records, for every page it reads, the links that page has to FAQ
articles (``faq_detail.html?id=N``), and every FAQ id that shows the "not
found" notice. Both are kept in S3 across the invocations of one cycle. When
the cycle ends, each link whose target was not found is a dead link on a
public page: they are sent in one message to an SNS topic (an email to the
site's owners), then the record is cleared for the next cycle.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any

import boto3
from aws_lambda_powertools import Logger
from botocore.exceptions import ClientError

logger = Logger(service="u-02-knowledge-pipeline")

_LOG_KEY = "_state/faq_links.json"
# Link text kept per link: enough to find the link on the page.
_TEXT_MAX = 80
# SNS message limit is 256 KB; stay well below it.
_MESSAGE_MAX_CHARS = 60_000


class FaqLinkLog:
    """FAQ links seen and FAQ ids not found during one crawl cycle."""

    def __init__(self) -> None:
        # target FAQ url -> {linking page url: link text}
        self.links: dict[str, dict[str, str]] = {}
        self.missing: set[str] = set()
        # Set when part of the cycle's record was lost (the stored log could
        # not be read mid-cycle): the report then says it may be incomplete.
        self.incomplete = False

    def add_link(self, target: str, page: str, text: str) -> None:
        texts = self.links.setdefault(target, {})
        if page not in texts or (not texts[page] and text):
            texts[page] = " ".join(text.split())[:_TEXT_MAX]

    def dead_links(self) -> list[tuple[str, str, str]]:
        """Return ``(target, page, text)`` for each link to an FAQ id not found.

        A link from a page that was itself not found is left out: that page
        is not shown to anyone.
        """
        return sorted(
            (target, page, text)
            for target in self.missing
            for page, text in self.links.get(target, {}).items()
            if page not in self.missing
        )

    def to_json(self) -> bytes:
        return json.dumps(
            {"links": self.links, "missing": sorted(self.missing), "incomplete": self.incomplete},
            ensure_ascii=False,
        ).encode("utf-8")

    @classmethod
    def from_json(cls, body: bytes) -> FaqLinkLog:
        data = json.loads(body.decode("utf-8"))
        log = cls()
        log.links = {
            str(t): {str(p): str(x) for p, x in v.items()} for t, v in data["links"].items()
        }
        log.missing = {str(u) for u in data["missing"]}
        log.incomplete = bool(data.get("incomplete", False))
        return log


class FaqLinkLogStore:
    """Keeps the :class:`FaqLinkLog` of the current cycle in S3. Never raises."""

    def __init__(self, bucket: str, client: Any | None = None) -> None:
        self._bucket = bucket
        self._client = client or boto3.client("s3")

    async def load(self, *, expected: bool) -> FaqLinkLog:
        """Return the stored log, or an empty one if absent, unreadable or corrupt.

        ``expected``: the cycle is under way, so a log should exist; an empty
        one returned instead is marked incomplete.
        """

        def _load() -> FaqLinkLog:
            try:
                response = self._client.get_object(Bucket=self._bucket, Key=_LOG_KEY)
                return FaqLinkLog.from_json(response["Body"].read())
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code", "") not in ("NoSuchKey", "404"):
                    logger.exception("failed to load FAQ link log; starting an empty one")
            except (json.JSONDecodeError, KeyError, TypeError, AttributeError, UnicodeDecodeError):
                logger.warning("FAQ link log is corrupt; starting an empty one")
            log = FaqLinkLog()
            log.incomplete = expected
            return log

        return await asyncio.to_thread(_load)

    async def save(self, log: FaqLinkLog) -> None:
        def _save() -> None:
            try:
                self._client.put_object(
                    Bucket=self._bucket,
                    Key=_LOG_KEY,
                    Body=log.to_json(),
                    ContentType="application/json",
                )
            except ClientError:
                logger.exception("failed to save FAQ link log; links of this invocation lost")

        await asyncio.to_thread(_save)


def format_report(
    dead: list[tuple[str, str, str]], env_name: str, *, incomplete: bool = False
) -> tuple[str, str]:
    """Return the ``(subject, message)`` of the report on ``dead`` links."""
    targets = sorted({target for target, _, _ in dead})
    subject = f"[{env_name}] 切れた FAQ リンク {len(dead)} 件 (FAQ {len(targets)} 件)"
    lines = [
        "週次クロールで、公開中のページから存在しない FAQ へのリンクが見つかりました。",
        "リンク先の FAQ には「ご指定のFAQは削除されたか見つかりません」と表示されます。",
        "",
    ]
    if incomplete:
        lines += ["※ この周回の記録の一部を読めなかったため、漏れがあるかもしれません。", ""]
    for target in targets:
        lines.append(f"■ {target}")
        for t, page, text in dead:
            if t == target:
                lines.append(f"  リンク元: {page}")
                lines.append(f"  リンクの文言: {text or '(文言なし)'}")
        lines.append("")
    message = "\n".join(lines)
    if len(message) > _MESSAGE_MAX_CHARS:
        message = message[:_MESSAGE_MAX_CHARS] + "\n…(以下省略)"
    return subject, message


def send_report(dead: list[tuple[str, str, str]], *, incomplete: bool = False) -> bool:
    """Publish the report to ``CRAWLER_REPORT_TOPIC_ARN``. Never raises.

    Returns whether it was sent. When it is not, every link is logged at
    ERROR, so the report is not lost with the log the cycle clears.
    """
    logger.warning("dead links to FAQ articles found", extra={"count": len(dead)})
    topic = os.environ.get("CRAWLER_REPORT_TOPIC_ARN", "")
    sent = False
    if topic:
        subject, message = format_report(
            dead, os.environ.get("ENV_NAME", ""), incomplete=incomplete
        )
        try:
            # SNS email subjects must be under 100 characters.
            boto3.client("sns").publish(TopicArn=topic, Subject=subject[:99], Message=message)
            sent = True
        except Exception:
            logger.exception("failed to send the dead FAQ link report")
    if not sent:
        logger.error("dead FAQ link report not sent", extra={"links": [list(d) for d in dead]})
    return sent
