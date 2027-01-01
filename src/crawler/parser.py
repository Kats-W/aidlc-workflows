"""HTML content extraction and chunking for the knowledge crawler.

:class:`ContentParser` turns a raw HTML page into a list of
:class:`ContentChunk` records: the visible body text is extracted with
BeautifulSoup, normalised, split into overlapping fixed-size chunks, and each
chunk is fingerprinted with a SHA-256 hash for diff detection.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

from aws_lambda_powertools import Logger
from bs4 import BeautifulSoup

from src.common.errors import ParseError

logger = Logger()

#: Default maximum characters per chunk.
DEFAULT_MAX_CHARS: int = 1500
#: Default overlap (characters) carried between consecutive chunks.
DEFAULT_OVERLAP_CHARS: int = 200
#: HTML elements whose contents are never part of the body text.
_NON_CONTENT_TAGS: tuple[str, ...] = ("script", "style", "noscript", "nav", "footer", "header")
#: The URL in a meta refresh ``content`` such as ``0; url=/landing/x/``.
_REFRESH = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*[;,]\s*url\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|(\S+))", re.IGNORECASE
)
#: A refresh slower than this may show a short notice first, so it is not a stub.
_REFRESH_MAX_DELAY_S = 1.0
#: A page with more body text than this is a real page even if it refreshes.
_STUB_MAX_BODY_CHARS = 200


@dataclass(frozen=True, slots=True)
class ContentChunk:
    """A single extracted, hashed content chunk ready for embedding.

    Attributes:
        chunk_id: Stable identifier (``{source_url_hash}#{index}``).
        source_url: The page the chunk was extracted from.
        index: Zero-based position of this chunk within the page.
        text: The chunk's plain text.
        content_hash: SHA-256 hex digest of ``text`` (diff fingerprint).
        page_version: The page's version: the SHA-256 of its chunks' hashes in
            order. Every chunk cut from one fetch of the page carries the same
            value, so a reader can tell chunks of one fetch from a mix of two.
        page_chunks: How many chunks that fetch of the page was cut into.
    """

    chunk_id: str
    source_url: str
    index: int
    text: str
    content_hash: str = field(default="")
    #: The page's <title> (for human-readable source attribution in the UI).
    title: str = field(default="")
    page_version: str = field(default="")
    page_chunks: int = field(default=0)


def page_version(content_hashes: list[str]) -> str:
    """Return a page's version from its chunks' ``content_hash`` values, in order."""
    return hashlib.sha256("\n".join(content_hashes).encode("utf-8")).hexdigest()


class ContentParser:
    """Extracts and chunks visible text from crawled HTML pages."""

    def __init__(
        self,
        max_chars: int = DEFAULT_MAX_CHARS,
        overlap_chars: int = DEFAULT_OVERLAP_CHARS,
    ) -> None:
        if overlap_chars >= max_chars:
            raise ValueError("overlap_chars must be smaller than max_chars")
        self._max_chars = max_chars
        self._overlap_chars = overlap_chars

    def parse(self, raw_html: bytes | str, source_url: str) -> list[ContentChunk]:
        """Parse ``raw_html`` into a list of hashed :class:`ContentChunk`.

        ``raw_html`` may be raw bytes; BeautifulSoup then detects the page
        encoding from its ``<meta charset>`` (some legacy sections are Shift_JIS
        with no HTTP charset header, which httpx would otherwise mis-decode).

        Raises:
            ParseError: If the HTML yields no extractable body text.
        """
        text = self._extract_text(raw_html)
        if not text:
            raise ParseError(f"no extractable text for {source_url}")
        title = self._extract_title(raw_html)

        url_hash = self.compute_hash(source_url)
        pieces = self._chunk(text, self._max_chars)
        hashes = [self.compute_hash(piece) for piece in pieces]
        version = page_version(hashes)
        chunks: list[ContentChunk] = []
        for index, (piece, digest) in enumerate(zip(pieces, hashes, strict=True)):
            chunks.append(
                ContentChunk(
                    chunk_id=f"{url_hash}#{index}",
                    source_url=source_url,
                    index=index,
                    text=piece,
                    content_hash=digest,
                    title=title,
                    page_version=version,
                    page_chunks=len(pieces),
                )
            )
        logger.debug("parsed page", extra={"source_url": source_url, "chunks": len(chunks)})
        return chunks

    def compute_hash(self, text: str) -> str:
        """Return the SHA-256 hex digest of ``text`` (UTF-8 encoded)."""
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def extract_links(self, html: bytes | str, base_url: str) -> list[str]:
        """Return absolute HTTP/HTTPS links found in ``html``, resolved against ``base_url``.

        Fragments are stripped; query strings are preserved.
        """
        try:
            soup = BeautifulSoup(html, "html.parser")
        except Exception:
            return []
        links: list[str] = []
        for tag in soup.find_all("a", href=True):
            href = str(tag["href"]).strip()
            absolute = urljoin(base_url, href)
            parsed = urlparse(absolute)
            if parsed.scheme in ("http", "https"):
                links.append(parsed._replace(fragment="").geturl())
        return links

    def link_texts(self, html: bytes | str, base_url: str) -> list[tuple[str, str]]:
        """Return ``(absolute url, link text)`` for each HTTP/HTTPS link in ``html``.

        The text is the link's visible text, else the ``alt`` of an image in it.
        """
        try:
            soup = BeautifulSoup(html, "html.parser")
        except Exception:
            return []
        found: list[tuple[str, str]] = []
        for tag in soup.find_all("a", href=True):
            absolute = urljoin(base_url, str(tag["href"]).strip())
            parsed = urlparse(absolute)
            if parsed.scheme not in ("http", "https"):
                continue
            text = tag.get_text(" ", strip=True)
            if not text:
                img = tag.find("img", alt=True)
                text = str(img["alt"]).strip() if img is not None else ""
            found.append((parsed._replace(fragment="").geturl(), text))
        return found

    def refresh_target(self, html: bytes | str, base_url: str) -> str | None:
        """Return the absolute URL a ``<meta http-equiv="refresh">`` sends to, or None.

        Such a page is a redirect stub: it has a title but no body, and the
        browser moves on to the target at once. ``httpx`` follows only HTTP
        redirects, so the crawler must follow this one itself. A page is a stub
        only if the refresh is (nearly) immediate and the body has almost no
        text: a delayed refresh or a page with content is indexed as usual.
        """
        try:
            soup = BeautifulSoup(html, "html.parser")
        except Exception:
            return None
        for meta in soup.find_all("meta"):
            if str(meta.get("http-equiv", "")).strip().lower() != "refresh":
                continue
            match = _REFRESH.search(str(meta.get("content", "")))
            if not match or float(match.group(1)) > _REFRESH_MAX_DELAY_S:
                continue
            if len(self._body_text(soup)) > _STUB_MAX_BODY_CHARS:
                return None
            raw = next(g for g in match.groups()[1:] if g is not None)
            target = urljoin(base_url, raw.strip())
            parsed = urlparse(target)
            if parsed.scheme in ("http", "https"):
                return str(parsed._replace(fragment="").geturl())
        return None

    @staticmethod
    def _body_text(soup: BeautifulSoup) -> str:
        body = soup.body
        if body is None:
            return ""
        for tag in body(list(_NON_CONTENT_TAGS)):
            tag.decompose()
        return re.sub(r"[\s　]+", "", body.get_text())

    def _extract_title(self, html: bytes | str) -> str:
        """Return the page's <title> text (collapsed whitespace), or ""."""
        try:
            soup = BeautifulSoup(html, "html.parser")
        except Exception:  # title is optional metadata; never fail on it
            return ""
        if soup.title and soup.title.string:
            return re.sub(r"[\s　]+", " ", soup.title.string).strip()
        return ""

    def _extract_text(self, html: bytes | str) -> str:
        """Extract and normalise the visible body text from ``html``."""
        try:
            soup = BeautifulSoup(html, "html.parser")
        except Exception as exc:  # malformed input the parser cannot recover from
            raise ParseError("failed to parse HTML") from exc

        for tag in soup(list(_NON_CONTENT_TAGS)):
            tag.decompose()

        raw = soup.get_text(separator=" ")
        # Collapse all runs of whitespace (incl. full-width spaces) to one space.
        normalised = re.sub(r"[\s　]+", " ", raw).strip()
        return normalised

    def _chunk(self, text: str, max_chars: int = DEFAULT_MAX_CHARS) -> list[str]:
        """Split ``text`` into overlapping chunks of at most ``max_chars``."""
        if len(text) <= max_chars:
            return [text]

        step = max_chars - self._overlap_chars
        pieces: list[str] = []
        start = 0
        length = len(text)
        while start < length:
            end = min(start + max_chars, length)
            pieces.append(text[start:end])
            if end >= length:
                break
            start += step
        return pieces
