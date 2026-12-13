"""Names of redirect stubs, kept for the pages they redirect to.

Some pages are redirect stubs: a ``<meta http-equiv="refresh">`` sends the
browser on to another page at once, and the stub holds nothing but its title
(e.g. 「au PAY 連携優遇プログラム」 → まとめて金利優遇). The crawler does not index
a stub. It records the stub's name for its target instead, and the target's
chunks carry that name (see :func:`src.crawler.parser.alias_prefix`), so a
question that uses the old name still finds the page that now explains it.

The registry outlives one crawl invocation and one BFS cycle: it is persisted
with the BFS state, because a target is often crawled before its stub.
"""

from __future__ import annotations

#: ``{target_url: {stub_url: stub_name}}``.
AliasMap = dict[str, dict[str, str]]


class AliasRegistry:
    """Mutable ``target → {stub: name}`` map with the operations the crawler needs."""

    def __init__(self, data: AliasMap | None = None) -> None:
        self._data: AliasMap = {t: dict(s) for t, s in (data or {}).items() if s}

    def record(self, stub_url: str, target_url: str, name: str) -> bool:
        """Record that ``stub_url`` (named ``name``) redirects to ``target_url``.

        A stub redirects to one target: an older entry for another target is
        dropped. Returns True when this changes the names of ``target_url``.
        """
        if stub_url == target_url:
            return False
        moved = self.forget(stub_url, keep=target_url)
        names = self._data.setdefault(target_url, {})
        changed = names.get(stub_url) != name
        names[stub_url] = name
        return changed or moved

    def forget(self, stub_url: str, keep: str | None = None) -> bool:
        """Drop ``stub_url`` from every target except ``keep``; True if any was dropped."""
        dropped = False
        for target in list(self._data):
            if target != keep and stub_url in self._data[target]:
                del self._data[target][stub_url]
                dropped = True
                if not self._data[target]:
                    del self._data[target]
        return dropped

    def names_for(self, target_url: str) -> list[str]:
        """Return the stub names recorded for ``target_url`` (sorted, non-empty)."""
        return sorted({n for n in self._data.get(target_url, {}).values() if n})

    def to_dict(self) -> AliasMap:
        """Return a JSON-ready copy."""
        return {t: dict(s) for t, s in sorted(self._data.items())}
