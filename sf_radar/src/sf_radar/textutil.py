"""Text helpers: URL canonicalisation, title normalisation, HTML to text."""

from __future__ import annotations

import hashlib
import re
import unicodedata
import warnings
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup, MarkupResemblesLocatorWarning

# Query parameters that only track the click, never change the page.
_TRACKING_PARAMS = re.compile(r"^(utm_.*|bc|cmp|d|nc|mc_.*|fbclid|gclid|ref|src|source|sf\d+)$", re.I)
_NON_WORD = re.compile(r"[^\w\s]")
_SPACES = re.compile(r"\s+")


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_url(url: str) -> str:
    """Lower-case scheme and host, drop fragment, tracking params and trailing slash."""
    parts = urlsplit(url.strip())
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _TRACKING_PARAMS.match(k)]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower() or "https", parts.netloc.lower(), path, urlencode(sorted(query)), ""))


# "Title | Salesforce Help", "Title | Hjælp til Salesforce", "Title | Salesforce Developers"
_SITE_SUFFIX = re.compile(r"\s+\|\s+[^|]*Salesforce[^|]*$")


def strip_publisher_suffix(title: str, publisher: str | None = None) -> str:
    """'Big news - Salesforce Ben' -> 'Big news'. Returns '' when nothing is left."""
    title = title.strip()
    if publisher and title.endswith(publisher):
        title = title[: -len(publisher)].rstrip(" -–—|").strip()
    return _SITE_SUFFIX.sub("", title).strip()


def normalize_title(title: str) -> str:
    """A key that matches the same headline across sources."""
    text = unicodedata.normalize("NFKD", title)
    text = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    text = _NON_WORD.sub(" ", text.lower())
    return _SPACES.sub(" ", text).strip()


def html_to_text(html: str | None, max_chars: int = 20_000) -> str | None:
    if not html:
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", MarkupResemblesLocatorWarning)
        soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "iframe", "svg"]):
        tag.decompose()
    text = soup.get_text(separator="\n")
    lines = (_SPACES.sub(" ", line).strip() for line in text.splitlines())
    text = "\n".join(line for line in lines if line)
    return text[:max_chars] or None
