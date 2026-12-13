"""Unit tests for :mod:`src.crawler.aliases`."""

from __future__ import annotations

from src.crawler.aliases import AliasRegistry


def test_record_and_names_for() -> None:
    reg = AliasRegistry()
    assert reg.record("https://x/stub/", "https://x/target/", "旧名") is True
    assert reg.record("https://x/stub/", "https://x/target/", "旧名") is False  # unchanged
    assert reg.names_for("https://x/target/") == ["旧名"]
    assert reg.names_for("https://x/other/") == []


def test_a_stub_moving_to_another_target_leaves_the_old_one() -> None:
    reg = AliasRegistry({"https://x/a/": {"https://x/stub/": "旧名"}})
    assert reg.record("https://x/stub/", "https://x/b/", "旧名") is True
    assert reg.names_for("https://x/a/") == []
    assert reg.to_dict() == {"https://x/b/": {"https://x/stub/": "旧名"}}


def test_forget_and_self_redirect() -> None:
    reg = AliasRegistry({"https://x/a/": {"https://x/stub/": "旧名"}})
    assert reg.record("https://x/a/", "https://x/a/", "自分") is False
    assert reg.forget("https://x/stub/") is True
    assert reg.forget("https://x/stub/") is False
    assert reg.to_dict() == {}
