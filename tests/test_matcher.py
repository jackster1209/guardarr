from dataclasses import replace

import pytest

from app.domain import Episode, Inventory, Rule, Series
from app.fixtures import JOHNNY_TITLES, johnny_files
from app.services.matcher import Matcher, normalize, parse


OLD = Series(1, 101, "Johnny Test", 2005, "standard")
NEW = Series(2, 202, "Johnny Test", 2021, "standard")
OTHER = Series(3, 303, "Cosmic School", 2017, "standard", ("Cosmic Academy",))
ANIME = Series(4, 404, "Orbit Study", 2020, "anime")
JOHNNY = tuple(Episode(100 + i, 1, 3, i, title) for i, title in enumerate(JOHNNY_TITLES, 1))


def test_all_13_broadcast_releases_and_sparse_shuffled():
    matcher = Matcher(Inventory((OLD,), JOHNNY))
    files = list(johnny_files())
    for order in (range(13), [12, 6, 0, 3, 11, 4, 1, 5, 2, 8, 9, 7, 10], [11, 1, 6]):
        results = matcher.batch([(files[i], "") for i in order])
        for i, match in zip(order, results):
            assert match.best.episode_ids == (101 + 2 * i, 102 + 2 * i)
            assert match.best.tier >= 2
            assert len(match.best.components) == 2


@pytest.mark.parametrize("title,tier", [
    ("A Lantern for the Snowmen", 3),
    ("A Lantern for the Snowman", 2),
])
def test_wrong_series_year_season_number_and_rule(title, tier):
    episodes = (
        Episode(310, 3, 9, 9, "An Unrelated Science Project"),
        Episode(311, 3, 9, 10, "Another Unrelated Science Project"),
        Episode(128, 1, 1, 3, "A Lantern for the Snowmen"),
    )
    rule = Rule("sonarr", 3, 303, 9, "seasonal:unit", offset=1)
    matcher = Matcher(Inventory((OLD, OTHER), episodes), [rule])
    result, = matcher.batch([(f"[Unit] Cosmic Academy 2017 S09E09 {title}.1080p.mkv", "")], scope=3)
    assert result.best.episode_ids == (128,)
    assert result.best.tier == tier
    assert len(result.best.conflicts) == 5
    assert result.scope_conflict and result.uncertain
    assert any(row.episode_ids == (311,) and row.tier == 0 for row in result.candidates)


def test_identical_title_reboots_and_number_only_hints():
    episodes = (*JOHNNY, Episode(201, 2, 3, 1, "A Very Different Reboot Adventure"))
    matcher = Matcher(Inventory((OLD, NEW), episodes))
    exact, hinted, empty = matcher.batch([
        (next(johnny_files()), ""),
        ("Johnny Test (2021) S03E01 Johnny vs. Bling-Bling Boy 3.mkv", ""),
        ("Johnny Test S03E01.mkv", ""),
    ], scope=2)
    assert exact.best.series_id == hinted.best.series_id == 1
    assert exact.scope_conflict and hinted.scope_conflict
    assert {candidate.series_id for candidate in empty.candidates} == {1, 2}
    assert empty.uncertain and "unverified" in empty.best.label


@pytest.mark.parametrize("filename", [
    "Johnny Test S03E01 Johnnyitis ... Unrelated Missing Segment.mkv",
    "Johnny Test S03E01 Johnnyitis ... Pilot.mkv",
])
def test_partial_pair_never_suggests_an_unsupported_second_title(filename):
    matcher = Matcher(Inventory((OLD,), JOHNNY))
    result, = matcher.batch([(filename, "")])
    assert result.best.episode_ids == (113,)
    assert result.best.tier == 1 and result.uncertain
    assert all(len(row.episode_ids) == 1 for row in result.candidates)


def test_incidental_substring_is_not_title_support():
    result, = Matcher(Inventory((OLD,), JOHNNY)).batch([
        ("Johnny Test S03E01 totally unrelated Johnnyitis filler words.mkv", ""),
    ])
    assert result.uncertain and result.best.tier == 0


def test_independent_pair_evidence_with_dots_and_competing_batch_pattern():
    matcher = Matcher(Inventory((OLD,), JOHNNY))
    files = list(johnny_files())[:5]
    files[4] = "Johnny.Test.S03E05.Johnnyitis.Johnny.Mustache.1080p.mkv"
    result = matcher.batch([(filename, "") for filename in files])[-1]
    assert result.best.episode_ids == (113, 114)
    assert result.best.tier == 3 and result.uncertain
    assert 1 in [row.tier for row in result.candidates]
    assert any(row.episode_ids == (109, 110) and row.tier == 0 for row in result.candidates)


def test_three_explicit_segments_require_all_three_titles():
    matcher = Matcher(Inventory((OLD,), JOHNNY))
    complete, incomplete = matcher.batch([
        ("Johnny Test S03E01 Johnnyitis ... Johnny Mustache ... Johnny Fu.mkv", ""),
        ("Johnny Test S03E01 Johnnyitis ... Johnny Mustache ... Unknown Chapter.mkv", ""),
    ])
    assert complete.best.episode_ids == (113, 114, 115) and complete.best.tier == 3
    assert incomplete.uncertain and all(row.tier <= 1 for row in incomplete.candidates)


@pytest.mark.parametrize("title", ["Pilot", "Episode 1", "TBA", "Finale"])
def test_exact_generic_titles_are_weak(title):
    matcher = Matcher(Inventory((OLD,), (Episode(101, 1, 3, 1, title),)))
    result, = matcher.batch([(f"Johnny Test S03E01 {title}.mkv", "")])
    assert result.best.tier == 1 and result.uncertain


def test_duplicate_and_near_tie_stay_uncertain():
    episodes = (Episode(101, 1, 3, 1, "A Lantern for the Snowmen"),
                Episode(201, 2, 3, 1, "A Lantern for the Snowmen"),
                Episode(202, 2, 4, 2, "A Lantern for the Snowman"))
    result, = Matcher(Inventory((OLD, NEW), episodes)).batch([
        ("Johnny Test 2005 S03E01 A Lantern for the Snowmen.mkv", ""),
    ])
    assert result.best.episode_ids == (101,)
    assert result.uncertain
    assert any("Competing full" in reason for reason in result.best.reasons)


def test_anime_absolute_range_and_missing_mapping():
    first = Episode(401, 4, 2, 1, "At the Far Observatory", 25)
    next_cour = Episode(402, 4, 3, 1, "Lamps of the Morning", 26)
    inventory = Inventory((ANIME,), (first, next_cour))
    matcher = Matcher(inventory)
    result, span = matcher.batch([("[Team] Orbit Study - 025 [1080p].mkv", ""),
                                  ("Orbit Study - 025-026.mkv", "")])
    assert result.best.episode_ids == (401,)
    assert span.best.episode_ids == (401, 402)
    assert result.uncertain and span.uncertain
    missing, = Matcher(replace(inventory, episodes=(replace(first, absolute=None),))).batch([
        ("Orbit Study - 025.mkv", ""),
    ])
    assert missing.best is None and missing.uncertain


def test_13_number_only_releases_are_never_doubled():
    episodes = tuple(Episode(i, 3, 3, i, f"Study {i}") for i in range(1, 14))
    batch = Matcher(Inventory((OTHER,), episodes)).batch([
        (f"Cosmic School S03E{i:02}.mkv", "Cosmic School (2017) Season 3") for i in range(1, 14)
    ])
    assert [match.best.episode_ids for match in batch] == [(i,) for i in range(1, 14)]
    assert all(match.best.tier == 0 and match.uncertain for match in batch)


def test_validated_pair_support_and_remembered_rules_suggest_unverified_mappings():
    files = list(johnny_files())[:3]
    inventory = Inventory((OLD,), JOHNNY)
    matcher = Matcher(inventory)
    support = matcher.batch([(name, "") for name in files] + [("Johnny Test S03E07.mkv", "")])[-1]
    assert support.best.episode_ids == (113, 114)
    assert support.uncertain and support.best.tier == 0
    rule = Rule("sonarr", 1, 101, 3, "seasonal:unit", span=2)
    result, = Matcher(inventory, [rule]).batch([("[Unit] Johnny Test S03E07.mkv", "")])
    assert result.best.episode_ids == (113, 114)
    assert result.uncertain and result.best.tier == 0


def test_unicode_alias_range_and_release_title_fallback():
    episodes = (Episode(1, 3, 2, 1, "Étoiles d’Été", aliases=("星空の旅",)),
                Episode(2, 3, 2, 2, "Les lumières de la forêt"))
    matcher = Matcher(Inventory((OTHER,), episodes))
    first, second, alias, span = matcher.batch([
        ("Cosmic School S02E01 E\u0301TOILES D’E\u0301TE\u0301.mkv", "Cosmic School S02E02 Les lumières de la forêt"),
        ("Cosmic School S02E01.mkv", "Cosmic School S02E02 Les lumières de la forêt"),
        ("Cosmic School S02E01 星空の旅.mkv", ""),
        ("Cosmic School S02E01-E02.mkv", ""),
    ])
    assert first.best.episode_ids == alias.best.episode_ids == (1,)
    assert first.parsed.source == "filename"
    assert second.best.episode_ids == (2,) and second.uncertain and second.parsed.source == "release"
    assert span.best.episode_ids == (1, 2) and span.best.tier == 0
    assert normalize(" José — AC/DC 2") == "josé ac dc 2"
    assert parse("Cosmic School S02E01 A Lantern / Long Shadows", matcher.series_names, "release").parts == (
        "a lantern", "long shadows",
    )
