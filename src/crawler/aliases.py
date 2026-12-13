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

#: ``{target_url: {stub_url: stub_name}}`` (the persisted form).
AliasMap = dict[str, dict[str, str]]

#: Redirect chains longer than this are cut (and loops end here).
MAX_HOPS = 10


class AliasRegistry:
    """Which stub redirects where, and the names each final page is known by.

    Stubs can chain (A → B → C, where B is a stub too): C is known by the names
    of both A and B. Every mutation returns the final pages whose names changed,
    so the crawler can re-crawl them and keep their chunks in step.
    """

    def __init__(self, data: AliasMap | None = None) -> None:
        self._fwd: dict[str, tuple[str, str]] = {
            stub: (target, name)
            for target, stubs in (data or {}).items()
            for stub, name in stubs.items()
            if stub != target
        }
        self._names: dict[str, list[str]] | None = None

    def final(self, url: str) -> str:
        """Follow ``url`` through recorded stubs to the page that holds content."""
        seen = {url}
        for _ in range(MAX_HOPS):
            nxt = self._fwd.get(url)
            if nxt is None or nxt[0] in seen:
                return url
            url = nxt[0]
            seen.add(url)
        return url

    def record(self, stub_url: str, target_url: str, name: str) -> set[str]:
        """Record that ``stub_url`` (named ``name``) redirects to ``target_url``.

        Returns the final pages whose names changed (empty if nothing changed).
        """
        if stub_url == target_url or self._fwd.get(stub_url) == (target_url, name):
            return set()
        before = {self.final(stub_url)} if stub_url in self._fwd else set()
        self._fwd[stub_url] = (target_url, name)
        self._names = None
        return (before | {self.final(stub_url)}) - {stub_url}

    def forget(self, stub_url: str) -> set[str]:
        """Drop ``stub_url`` (it no longer redirects); return the final pages affected."""
        if stub_url not in self._fwd:
            return set()
        before = self.final(stub_url)
        del self._fwd[stub_url]
        self._names = None
        return {before} - {stub_url}

    def names_for(self, target_url: str) -> list[str]:
        """Return every name ``target_url`` is known by through chains (sorted)."""
        if self._names is None:
            names: dict[str, set[str]] = {}
            for stub, (_, name) in self._fwd.items():
                if name:
                    names.setdefault(self.final(stub), set()).add(name)
            self._names = {t: sorted(n) for t, n in names.items()}
        return list(self._names.get(target_url, []))

    def to_dict(self) -> AliasMap:
        """Return the persisted form."""
        out: AliasMap = {}
        for stub, (target, name) in sorted(self._fwd.items()):
            out.setdefault(target, {})[stub] = name
        return out
