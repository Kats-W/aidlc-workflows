"""Unit tests for :mod:`src.crawler.aliases`."""

from __future__ import annotations

from src.crawler.aliases import AliasRegistry

S, T, U = "https://x/stub/", "https://x/target/", "https://x/other/"


def test_record_and_names_for() -> None:
    reg = AliasRegistry()
    assert reg.record(S, T, "旧名") == {T}
    assert reg.record(S, T, "旧名") == set()  # unchanged
    assert reg.names_for(T) == ["旧名"]
    assert reg.names_for(U) == []


def test_a_stub_moving_to_another_target_affects_both() -> None:
    reg = AliasRegistry({T: {S: "旧名"}})
    assert reg.record(S, U, "旧名") == {T, U}
    assert reg.names_for(T) == []
    assert reg.to_dict() == {U: {S: "旧名"}}


def test_forget_returns_the_page_that_carried_the_name() -> None:
    reg = AliasRegistry({T: {S: "旧名"}})
    assert reg.record(T, T, "自分") == set()
    assert reg.forget(S) == {T}
    assert reg.forget(S) == set()
    assert reg.to_dict() == {}


def test_chain_gives_the_final_page_every_name() -> None:
    a, b, c = "https://x/a/", "https://x/b/", "https://x/c/"
    reg = AliasRegistry()
    reg.record(b, c, "B")
    assert reg.record(a, b, "A") == {c}
    assert reg.final(a) == c
    assert reg.names_for(c) == ["A", "B"]
    assert reg.names_for(b) == []
    # b becomes a real page: a's name now belongs to b, and c loses both.
    assert reg.forget(b) == {c}
    assert reg.names_for(b) == ["A"]
    assert reg.names_for(c) == []


def test_loop_ends() -> None:
    a, b = "https://x/a/", "https://x/b/"
    reg = AliasRegistry({b: {a: "A"}, a: {b: "B"}})
    assert reg.final(a) in {a, b}
    reg.names_for(a)  # terminates
