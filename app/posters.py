"""btttr.cc poster URL construction.

One builder for every option combination, shared by the fetcher, the preview
proxy and any caller that needs to show the URL it would request. The shape is
a contract: the default options fetch the same poster - and get the same ETag -
as the pre-options code, so upgrading an existing installation changes no
poster. The request strings differ in one spot: the old client always sent
``?lang=en`` and the builder omits a key left at its default; btttr.cc treats
the two as the same image::

    https://btttr.cc/{segment}/imdb/poster-default/{imdb_id}.jpg[?query]

``segment`` starts from the genre/rating switches - ``poster`` (both),
``poster-g`` (genre only), ``poster-r`` (rating only), ``poster-n`` (neither) -
then appends ``q`` for quality tags and ``a`` for the age rating. The plain
``poster`` base joins them with a dash (``poster-q``, ``poster-qa``); a base
that already carries one appends directly (``poster-gq``, ``poster-gqa``).

The query follows a fixed order - ``tag``, ``lang``, ``rs`` - and omits every
key left at its default: ``tag=none`` only when trend tags are off, ``lang``
only when it is not ``en``, ``rs`` only when the source is not ``avg``.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import quote, urlencode

BASE_URL = "https://btttr.cc"

# btttr.cc languages. Lowercase is part of the contract: the service compares
# the value as sent.
LANGUAGES: tuple[str, ...] = (
    "en",
    "es",
    "fr",
    "de",
    "it",
    "nl",
    "pl",
    "ru",
    "tr",
    "ar",
    "ja",
    "ko",
    "zh",
    "hi",
    "sv",
    "cs",
)

# Case-sensitive two-letter codes: ``IM`` (IMDb) is not ``im``.
RATING_SOURCES: tuple[str, ...] = ("avg", "IM", "TM", "RT", "MC", "TR", "LB", "RE")


@dataclass(frozen=True)
class PosterOptions:
    """Every btttr.cc option; the defaults are the legacy URL's options."""

    lang: str = "en"
    trend_tags: bool = True
    quality_tags: bool = False
    show_genre: bool = True
    show_rating: bool = True
    age_rating: bool = False
    rating_source: str = "avg"

    def __post_init__(self) -> None:
        # The two closed sets are validated here, at the single point of
        # construction, so an unknown code can never reach a URL or a hash.
        if self.lang not in LANGUAGES:
            raise ValueError(
                f"unknown language: {self.lang!r}; expected one of {LANGUAGES}"
            )
        if self.rating_source not in RATING_SOURCES:
            raise ValueError(
                f"unknown rating source: {self.rating_source!r}; "
                f"expected one of {RATING_SOURCES}"
            )


def _segment(opts: PosterOptions) -> str:
    if opts.show_genre:
        base = "poster" if opts.show_rating else "poster-g"
    elif opts.show_rating:
        base = "poster-r"
    else:
        base = "poster-n"

    suffix = ("q" if opts.quality_tags else "") + ("a" if opts.age_rating else "")
    if not suffix:
        return base
    return f"{base}-{suffix}" if base == "poster" else f"{base}{suffix}"


def _query(opts: PosterOptions) -> list[tuple[str, str]]:
    """Query parameters in the fixed ``tag, lang, rs`` order."""
    params: list[tuple[str, str]] = []
    if not opts.trend_tags:
        params.append(("tag", "none"))
    if opts.lang != "en":
        params.append(("lang", opts.lang))
    if opts.rating_source != "avg":
        params.append(("rs", opts.rating_source))
    return params


def poster_url(imdb_id: str, opts: PosterOptions) -> str:
    """The btttr.cc poster URL for ``imdb_id`` under ``opts``.

    ``imdb_id`` is percent-encoded with no safe characters, so an id carrying
    ``?``, ``&`` or ``/`` cannot inject query keys or climb out of the path
    segment. Callers taking it from a request should still reject a shape other
    than the ``tt`` id form: encoding prevents injection, not a pointless fetch.
    """
    escaped = quote(imdb_id, safe="")
    url = f"{BASE_URL}/{_segment(opts)}/imdb/poster-default/{escaped}.jpg"
    query = urlencode(_query(opts))
    return f"{url}?{query}" if query else url


def _canonical(opts: PosterOptions) -> str:
    """Field-ordered form the hash is taken over.

    Every value comes from a closed set, so the unit separator cannot occur
    inside a field. Reordering or adding a field changes every hash, which is
    a deliberate invalidation: the next run refetches all posters once.
    """
    flags = "".join(
        "1" if flag else "0"
        for flag in (
            opts.trend_tags,
            opts.quality_tags,
            opts.show_genre,
            opts.show_rating,
            opts.age_rating,
        )
    )
    return "\x1f".join((opts.lang, opts.rating_source, flags))


def options_hash(opts: PosterOptions) -> str:
    """Stable 16-hex-character digest of ``opts``.

    Stored next to each fetched poster: a row whose hash differs from the
    current one was generated with other options and must be refetched.
    """
    return sha256(_canonical(opts).encode("utf-8")).hexdigest()[:16]
