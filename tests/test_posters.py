"""Tests for app.posters: the verified btttr.cc URL scheme and options hash."""

import re
from dataclasses import fields, replace
from urllib.parse import urlparse

import pytest

from app.posters import (
    LANGUAGES,
    RATING_SOURCES,
    PosterOptions,
    options_hash,
    poster_url,
)

# every path test uses the same id and host; only the segment differs
_URL = "https://btttr.cc/{segment}/imdb/poster-default/tt1.jpg"
_LEGACY = "https://btttr.cc/poster/imdb/poster-default/tt1.jpg"


def test_closed_sets_are_the_verified_values():
    assert LANGUAGES == (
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
    assert RATING_SOURCES == ("avg", "IM", "TM", "RT", "MC", "TR", "LB", "RE")


def test_defaults_reproduce_the_legacy_options():
    assert PosterOptions() == PosterOptions(
        lang="en",
        trend_tags=True,
        quality_tags=False,
        show_genre=True,
        show_rating=True,
        age_rating=False,
        rating_source="avg",
    )


@pytest.mark.parametrize(
    ("show_genre", "show_rating", "quality_tags", "age_rating", "segment"),
    [
        # both: the plain base joins the extras with a dash
        (True, True, False, False, "poster"),
        (True, True, True, False, "poster-q"),
        (True, True, False, True, "poster-a"),
        (True, True, True, True, "poster-qa"),
        # genre only
        (True, False, False, False, "poster-g"),
        (True, False, True, False, "poster-gq"),
        (True, False, False, True, "poster-ga"),
        (True, False, True, True, "poster-gqa"),
        # rating only
        (False, True, False, False, "poster-r"),
        (False, True, True, False, "poster-rq"),
        (False, True, False, True, "poster-ra"),
        (False, True, True, True, "poster-rqa"),
        # neither: the base carries the n and still appends directly
        (False, False, False, False, "poster-n"),
        (False, False, True, False, "poster-nq"),
        (False, False, False, True, "poster-na"),
        (False, False, True, True, "poster-nqa"),
    ],
)
def test_all_sixteen_path_combinations(
    show_genre, show_rating, quality_tags, age_rating, segment
):
    opts = PosterOptions(
        show_genre=show_genre,
        show_rating=show_rating,
        quality_tags=quality_tags,
        age_rating=age_rating,
    )

    assert poster_url("tt1", opts) == _URL.format(segment=segment)


def test_trend_tags_on_adds_no_query():
    assert poster_url("tt1", PosterOptions(trend_tags=True)) == _LEGACY


def test_trend_tags_off_adds_tag_none():
    assert poster_url("tt1", PosterOptions(trend_tags=False)) == _LEGACY + "?tag=none"


@pytest.mark.parametrize("lang", LANGUAGES)
def test_lang_key_is_present_for_every_language_but_en(lang):
    url = poster_url("tt1", PosterOptions(lang=lang))

    assert url == (_LEGACY if lang == "en" else f"{_LEGACY}?lang={lang}")


@pytest.mark.parametrize("source", RATING_SOURCES)
def test_rs_key_is_present_for_every_source_but_avg(source):
    url = poster_url("tt1", PosterOptions(rating_source=source))

    # the codes are case-sensitive: IM is not im
    assert url == (_LEGACY if source == "avg" else f"{_LEGACY}?rs={source}")


@pytest.mark.parametrize(
    ("opts", "query"),
    [
        (
            PosterOptions(lang="pl", trend_tags=False, rating_source="TM"),
            "?tag=none&lang=pl&rs=TM",
        ),
        (PosterOptions(lang="pl", trend_tags=False), "?tag=none&lang=pl"),
        (PosterOptions(trend_tags=False, rating_source="IM"), "?tag=none&rs=IM"),
        (PosterOptions(lang="de", rating_source="LB"), "?lang=de&rs=LB"),
    ],
)
def test_query_keys_keep_the_tag_lang_rs_order(opts, query):
    assert poster_url("tt1", opts) == _LEGACY + query


# One alternative value per option. The field-driven test below reads this map,
# so adding a dataclass field without an entry here fails loudly instead of
# silently escaping the hash coverage.
_ALTERNATIVES: dict[str, object] = {
    "lang": "pl",
    "trend_tags": False,
    "quality_tags": True,
    "show_genre": False,
    "show_rating": False,
    "age_rating": True,
    "rating_source": "IM",
}


def test_every_option_has_a_hash_sample_value():
    assert {field.name for field in fields(PosterOptions)} == set(_ALTERNATIVES)


@pytest.mark.parametrize("option_field", fields(PosterOptions), ids=lambda f: f.name)
def test_options_hash_changes_for_each_single_option(option_field):
    changed = replace(
        PosterOptions(), **{option_field.name: _ALTERNATIVES[option_field.name]}
    )

    assert options_hash(changed) != options_hash(PosterOptions())


def test_every_single_option_variation_hashes_distinctly():
    base = PosterOptions()
    variants = [base] + [
        replace(base, **{name: value}) for name, value in _ALTERNATIVES.items()
    ]

    assert len({options_hash(opts) for opts in variants}) == len(variants)


def test_options_hash_is_stable_for_equal_options():
    first = PosterOptions(lang="pl", quality_tags=True, rating_source="TM")
    second = PosterOptions(lang="pl", quality_tags=True, rating_source="TM")

    assert options_hash(first) == options_hash(second)


def test_options_hash_is_sixteen_lowercase_hex_characters():
    assert re.fullmatch(r"[0-9a-f]{16}", options_hash(PosterOptions()))


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("lang", "xx", "unknown language"),
        ("lang", "EN", "unknown language"),
        ("rating_source", "im", "unknown rating source"),
        ("rating_source", "", "unknown rating source"),
    ],
)
def test_values_outside_the_closed_sets_are_rejected(field, value, message):
    with pytest.raises(ValueError, match=message):
        PosterOptions(**{field: value})


def test_legacy_explicit_language_url_is_unchanged():
    # for a non-en language the old client sent exactly this string
    assert (
        poster_url("tt1", PosterOptions(lang="pl"))
        == "https://btttr.cc/poster/imdb/poster-default/tt1.jpg?lang=pl"
    )


def test_legacy_en_default_is_the_same_image_not_the_same_string():
    # The old client always appended ?lang=en. btttr.cc answers that and the
    # omitted parameter with the same image and the same ETag, so the builder
    # omits the key at its default and only the spelling of the request differs.
    assert poster_url("tt1", PosterOptions()) == _LEGACY
    assert poster_url("tt1", PosterOptions(lang="en")) == _LEGACY


@pytest.mark.parametrize(
    ("imdb_id", "encoded"),
    [
        # a second query key would win over the builder's own keys
        ("tt1.jpg?lang=pl&x=", "tt1.jpg%3Flang%3Dpl%26x%3D"),
        # encoded slashes cannot climb out of the poster-default segment
        ("tt1/../../evil", "tt1%2F..%2F..%2Fevil"),
    ],
)
def test_untrusted_id_is_percent_encoded(imdb_id, encoded):
    url = poster_url(imdb_id, PosterOptions())
    parsed = urlparse(url)

    assert url == f"https://btttr.cc/poster/imdb/poster-default/{encoded}.jpg"
    assert parsed.netloc == "btttr.cc"
    assert parsed.path == f"/poster/imdb/poster-default/{encoded}.jpg"
    assert parsed.query == ""


def test_injected_id_adds_no_query_key():
    url = poster_url("tt1.jpg?lang=pl&x=", PosterOptions())

    assert "lang=" not in url
    assert "&" not in url
    assert "?" not in url


def test_normal_imdb_id_is_unchanged():
    assert (
        poster_url("tt0111161", PosterOptions())
        == "https://btttr.cc/poster/imdb/poster-default/tt0111161.jpg"
    )
