import re
import unicodedata
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from pathlib import PurePosixPath

from rapidfuzz import fuzz, process


NUMBER = re.compile(r"(?<!\w)s(\d{1,3})[ ._-]*e(\d{1,4})(?:(?:-e?|e)(\d{1,4}))?(?!\d)", re.I)
ABSOLUTE = re.compile(r"(?<!\w)(\d{1,4})(?:-(\d{1,4}))?(?!\w)")
YEAR = re.compile(r"(?<!\w)(?:19|20)\d{2}(?!\w)")
TECH = re.compile(
    r"(?<!\w)(?:\d{3,4}[pi]|[xh][ .]?26[45]|web[ ._-]?(?:dl|rip)|blu[ ._-]?ray|"
    r"hevc|av1|aac|flac|hdtv|dvdrip|2160p|10bit|remux|proper|repack|hdr10)(?!\w)", re.I,
)
SEPARATOR = re.compile(r"\.{2,}|[/|;]+|\s+(?:\+|&|–|—|-)\s+")
GROUP = re.compile(r"^\[([^\]]{1,80})\]\s*")
GENERIC = re.compile(
    r"(?:pilot|untitled|untitled episode|tba|tbd|to be announced|unknown|"
    r"episode(?: \d+)?|ep ?\d+|part \d+|chapter \d+|special(?: \d+)?|finale|"
    r"season finale|premiere|season premiere|recap|\d+)"
)
MIN_FUZZY = 90
MARGIN = 10


def normalize(value):
    value = unicodedata.normalize("NFC", value).casefold().replace("'", "").replace("’", "")
    return " ".join("".join(char if char.isalnum() or unicodedata.category(char).startswith("M")
                            else " " for char in value).split())


def distinctive(title):
    return bool(title and not GENERIC.fullmatch(title) and (
        len(title) >= 4 or sum(unicodedata.east_asian_width(char) in {"W", "F"} for char in title) >= 2
    ))


def numbers(first, last):
    if not last:
        return (int(first),)
    start, end = int(first), int(last)
    return tuple(range(start, end + 1)) if start <= end <= start + 49 else ()


@dataclass(frozen=True)
class Parsed:
    raw: str
    title: str
    parts: tuple[str, ...]
    source: str
    series: str = ""
    year: int | None = None
    season: int | None = None
    numbered: tuple[int, ...] = ()
    absolute: tuple[int, ...] = ()
    quality: str = ""
    group: str = ""

    @property
    def fingerprint(self):
        scheme = "seasonal" if self.season is not None else "absolute"
        return f"{scheme}:{self.group}" if self.group and (self.numbered or self.absolute) else ""


def parse(raw, series_names, source="filename"):
    if source == "filename":
        stem = PurePosixPath(raw).name.rsplit(".", 1)[0] if "." in PurePosixPath(raw).name else raw
    else:
        stem = re.sub(r"\.(?:nzb|mkv|mp4|avi|m4v|ts)$", "", raw, flags=re.I)
    group_match = GROUP.match(stem)
    group = normalize(group_match[1]) if group_match else ""
    if group_match:
        stem = stem[group_match.end():]
    tech = TECH.search(stem)
    quality = tech[0] if tech else ""
    if tech:
        suffix = re.search(r"-([\w][\w.-]{0,40})$", stem[tech.end():])
        group = group or (normalize(suffix[1]) if suffix else "")
        stem = stem[:tech.start()]
    seasonal = NUMBER.search(stem)
    absolute, numbered, season = (), (), None
    prefix, title = "", stem
    if seasonal:
        season = int(seasonal[1])
        numbered = numbers(seasonal[2], seasonal[3])
        prefix, title = stem[:seasonal.start()], stem[seasonal.end():]
    else:
        for marker in ABSOLUTE.finditer(stem):
            before = normalize(stem[:marker.start()])
            without_year = YEAR.sub("", before).strip()
            if 1900 <= int(marker[1]) <= 2099:
                continue
            if (before in series_names or without_year in series_names or not before
                    or re.search(r"\s-\s*$", stem[:marker.start()])):
                absolute = numbers(marker[1], marker[2])
                prefix, title = stem[:marker.start()], stem[marker.end():]
                break
    year_label = YEAR.search(prefix)
    series = normalize(prefix)
    if year_label and series not in series_names:
        series = normalize(YEAR.sub("", prefix))
    if not prefix and not (seasonal or absolute):
        # Strip known series prefixes only when the release explicitly delimits its title.
        chunks = SEPARATOR.split(title, maxsplit=1)
        if len(chunks) == 2 and normalize(chunks[0]) in series_names:
            series, title = normalize(chunks[0]), chunks[1]
    cleaned = normalize(title)
    if cleaned in series_names or (not prefix and any(
        re.fullmatch(re.escape(name) + r"(?: (?:19|20)\d{2})?(?: (?:season|s) ?\d{1,3})?", cleaned)
        for name in series_names if cleaned.startswith(name)
    )):
        cleaned, title = "", ""
    parts = tuple(value for part in SEPARATOR.split(title) if (value := normalize(part)))
    return Parsed(raw, cleaned, parts, source, series, int(year_label[0]) if year_label else None,
                  season, numbered, absolute, quality, group)


@dataclass(frozen=True)
class Candidate:
    series_id: int
    episode_ids: tuple[int, ...]
    tier: int
    score: float
    components: tuple[float, ...]
    reasons: tuple[str, ...]
    conflicts: tuple[str, ...]
    hint: tuple[int, ...]
    coverage: float = 1.0
    corroboration: int = 0

    @property
    def rank(self):
        return (self.tier, self.score, min(self.components, default=0), self.coverage,
                self.corroboration, self.hint)

    @property
    def label(self):
        return {3: "Distinctive exact title", 2: "Strong fuzzy title", 1: "Partial or ambiguous title",
                0: "Numbering only · unverified"}[self.tier]


@dataclass(frozen=True)
class Match:
    parsed: Parsed
    candidates: tuple[Candidate, ...]
    uncertain: bool
    scope_conflict: bool
    incomplete_metadata: bool

    @property
    def best(self):
        return self.candidates[0] if self.candidates else None

    def evidence(self):
        return {
            "parsed": asdict(self.parsed),
            "candidates": [dict(asdict(row), label=row.label) for row in self.candidates],
            "uncertain": self.uncertain, "scope_conflict": self.scope_conflict,
            "incomplete_metadata": self.incomplete_metadata,
        }


class Matcher:
    def __init__(self, inventory, rules=(), instance="sonarr"):
        self.rules = tuple(rule for rule in rules if rule.enabled and rule.instance == instance)
        self.series = {row.id: row for row in inventory.series}
        self.episodes = {row.id: row for row in inventory.episodes}
        self.names = {row.id: {normalize(title) for title in (row.title, *row.aliases)}
                      for row in self.series.values()}
        self.series_names = set().union(*self.names.values())
        self.title_ids = defaultdict(set)
        self.by_series = defaultdict(list)
        self.seasonal = defaultdict(list)
        self.absolute = defaultdict(list)
        for episode in inventory.episodes:
            self.by_series[episode.series_id].append(episode)
            self.seasonal[episode.series_id, episode.season, episode.number].append(episode)
            if episode.absolute is not None:
                self.absolute[episode.series_id, episode.absolute].append(episode)
            for name in (episode.title, *episode.aliases):
                key = normalize(name)
                if key:
                    self.title_ids[key].add(episode.id)
        self.titles = tuple(sorted(self.title_ids))
        self.incomplete = any(not normalize(row.title) for row in inventory.episodes)

    @lru_cache(maxsize=512)
    def title_hits(self, title):
        if not title:
            return ()
        # All titles participate in retrieval, independent of parsed series/season.
        # Keep every exact hit and a bounded set of fuzzy title strings.
        hits = [(title, 100.0)] if title in self.title_ids else []
        if distinctive(title):
            hits.extend((key, score) for key, score, _ in process.extract(
                title, self.titles, scorer=fuzz.ratio, score_cutoff=82, limit=12,
            ) if key != title and distinctive(key))
        return tuple((key, score) for key, score in hits)

    def candidate(self, episodes, parsed, tier, score, components, reason, coverage=1.0, rule=False):
        ids = tuple(row.id for row in episodes)
        series = self.series[episodes[0].series_id]
        name_match = parsed.series in self.names[series.id]
        year_match = bool(parsed.year and parsed.year == series.year)
        season_match = parsed.season is not None and all(r.season == parsed.season for r in episodes)
        number_match = (parsed.numbered and tuple(row.number for row in episodes) == parsed.numbered
                        or parsed.absolute and tuple(row.absolute for row in episodes) == parsed.absolute)
        conflicts = []
        if parsed.series and not name_match:
            conflicts.append("Release series label differs")
        if parsed.year and series.year and not year_match:
            conflicts.append("Release year differs")
        if parsed.season is not None and not season_match:
            conflicts.append("Release season differs")
        if (parsed.numbered or parsed.absolute) and not number_match:
            conflicts.append("Release numbering differs")
        return Candidate(series.id, ids, tier, round(score, 2), tuple(round(x, 2) for x in components),
                         (reason,), tuple(conflicts), tuple(map(int, (name_match, year_match, season_match,
                                                                        rule, bool(number_match)))), coverage)

    def title_candidates(self, parsed):
        if not parsed.title:
            return []
        result = []
        multi = len(parsed.parts) > 1
        for key, score in self.title_hits(parsed.title):
            tier = 3 if score == 100 else 2 if score >= MIN_FUZZY else 1
            if not distinctive(parsed.title) or not distinctive(key) or (multi and score < 100):
                tier = 1
            for episode_id in sorted(self.title_ids[key]):
                result.append(self.candidate((self.episodes[episode_id],), parsed, tier, score, (score,),
                                             "Full episode title" if tier >= 2 else "Weak or generic title"))
        tokens = parsed.title.split()
        splits = []
        if 2 <= len(parsed.parts) <= 8:
            splits.append(parsed.parts)
        elif not multi and len(tokens) <= 40:
            splits.extend((" ".join(tokens[:index]), " ".join(tokens[index:]))
                          for index in range(1, len(tokens)))
        partials = set()
        for parts in splits:
            for episodes, keys, scores in self.adjacent_segments(parts):
                score = fuzz.ratio(parsed.title, " ".join(keys))
                if score >= MIN_FUZZY:
                    tier = 3 if score == min(scores) == 100 else 2
                    result.append(self.candidate(episodes, parsed, tier, score,
                                                 scores, "All adjacent segment titles"))
            if not multi and len(tokens) > 1:
                partials.update(parts)
        for part in (parsed.parts if multi else sorted(partials)):
            if part == parsed.title or not distinctive(part):
                continue
            for key, similarity in self.title_hits(part):
                if similarity >= MIN_FUZZY and distinctive(key):
                    coverage = min(0.99, len(part) / len(parsed.title))
                    for episode_id in sorted(self.title_ids[key]):
                        result.append(self.candidate((self.episodes[episode_id],), parsed, 1,
                                                     similarity, (similarity,), "One title component matched",
                                                     round(coverage, 3)))
        return result

    def adjacent_segments(self, parts):
        hits = []
        for part in parts:
            if not distinctive(part):
                return ()
            matches = {}
            for key, score in self.title_hits(part):
                if score >= MIN_FUZZY and distinctive(key):
                    for ident in self.title_ids[key]:
                        matches[ident] = max(matches.get(ident, (0, "")), (score, key))
            if not matches:
                return ()
            hits.append(matches)
        chains = [((self.episodes[ident],), (key,), (score,))
                  for ident, (score, key) in sorted(hits[0].items())]
        for matches in hits[1:]:
            next_chains = []
            for episodes, keys, scores in chains:
                last = episodes[-1]
                adjacent = self.seasonal[last.series_id, last.season, last.number + 1]
                # Colliding catalogue episode numbers require a manual decision.
                if len(adjacent) == 1 and adjacent[0].id in matches:
                    episode = adjacent[0]
                    score, key = matches[episode.id]
                    next_chains.append((episodes + (episode,), keys + (key,), scores + (score,)))
            chains = next_chains
        return chains

    def numbered_candidates(self, parsed, scope, paired_groups):
        result = []
        for series in self.series.values():
            if series.id != scope and parsed.series not in self.names[series.id]:
                continue

            def add(rows, reason, rule=False, corroboration=0):
                if rows and all(len(items) == 1 for items in rows):
                    candidate = self.candidate(tuple(items[0] for items in rows), parsed, 0,
                                               0, (), reason, rule=rule)
                    result.append(replace(candidate, corroboration=corroboration))

            for season in {parsed.season} - {None}:
                add([self.seasonal[series.id, season, n] for n in parsed.numbered], "Seasonal numbering")
                if len(parsed.numbered) == 1:
                    source = parsed.numbered[0]
                    if (series.id, season) in paired_groups:
                        add([self.seasonal[series.id, season, n] for n in (2 * source - 1, 2 * source)],
                            "Paired numbering corroborated by other filenames",
                            corroboration=paired_groups[series.id, season])
            if parsed.absolute:
                add([self.absolute[series.id, n] for n in parsed.absolute], "Sonarr absolute-number metadata")
            values = parsed.numbered or parsed.absolute
            if len(values) == 1 and parsed.fingerprint:
                for rule in self.rules:
                    if (rule.series_id == series.id and rule.tvdb_id == series.tvdb_id
                            and parsed.fingerprint == rule.fingerprint
                            and (parsed.season is None or rule.season == parsed.season)):
                        add([self.seasonal[series.id, rule.season, n] for n in rule.episode_numbers(values[0])],
                            f"Remembered rule {rule.id or ''} revision {rule.revision}".strip(), rule=True)
        return result

    def parse_file(self, filename, release):
        parsed = parse(filename, self.series_names)
        if parsed.title or not release:
            return parsed
        job = parse(release, self.series_names, "release")
        if job.title:
            return replace(parsed, title=job.title, parts=job.parts, source="release",
                           series=parsed.series or job.series, year=parsed.year or job.year,
                           season=parsed.season if parsed.season is not None else job.season,
                           numbered=parsed.numbered or job.numbered, absolute=parsed.absolute or job.absolute,
                           group=parsed.group or job.group)
        return parsed

    def rank(self, parsed, options, scope):
        merged = {}
        for row in options:
            previous = merged.get(row.episode_ids)
            if previous is None:
                merged[row.episode_ids] = row
            else:
                lead = max((previous, row), key=lambda candidate: candidate.rank)
                merged[row.episode_ids] = replace(
                    lead, reasons=tuple(dict.fromkeys(previous.reasons + row.reasons)),
                )
        ranked = sorted(merged.values(), key=lambda row: (row.rank, -row.series_id,
                                                           tuple(-i for i in row.episode_ids)), reverse=True)
        strong = [row for row in ranked if row.tier >= 2 and row.coverage == 1]
        # Score meaningful full alternatives, including a close fuzzy competitor below the strong threshold.
        close = bool(strong and any(
            row.coverage == 1 and row.tier >= 1 and strong[0].score - row.score < MARGIN
            for row in ranked if row.episode_ids != strong[0].episode_ids
        ))
        best = ranked[0] if ranked else None
        conflicting_rule = bool(best and best.tier >= 2 and any(
            any(reason.startswith("Remembered rule ") for reason in row.reasons)
            for row in ranked if row.episode_ids != best.episode_ids
        ))
        if conflicting_rule:
            ranked[0] = replace(best, conflicts=best.conflicts + ("Remembered numbering rule disagrees",))
            best = ranked[0]
        uncertain = (not strong or close or parsed.source != "filename" or self.incomplete
                     or bool(best and best.conflicts))
        if close:
            ranked = [replace(row, reasons=row.reasons + ("Competing full title within the similarity margin",))
                      if row.coverage == 1 and row.tier >= 1 else row for row in ranked]
        scope_conflict = bool(scope is not None and any(row.series_id != scope for row in strong)
                              and (not best or best.series_id != scope or close))
        shown = ranked[:12]
        scoped = next((row for row in ranked if row.series_id == scope), None)
        if scoped and scoped not in shown:
            shown.append(scoped)
        external = next((row for row in ranked if row.series_id != scope and row.tier >= 2), None)
        if scope and external and external not in shown:
            shown.append(external)
        return Match(parsed, tuple(shown), uncertain, scope_conflict, self.incomplete)

    def batch(self, files, scope=None):
        prepared = []
        support = defaultdict(set)
        for filename, release in files:
            parsed = self.parse_file(filename, release)
            titles = self.title_candidates(parsed)
            prepared.append((parsed, titles))
            result = self.rank(parsed, titles, scope)
            top = result.best
            if (top and top.tier >= 2 and len(top.episode_ids) == 2 and
                    not any("Competing full" in reason for reason in top.reasons)
                    and parsed.source == "filename" and len(parsed.numbered) == 1):
                pair = [self.episodes[key] for key in top.episode_ids]
                source = parsed.numbered[0]
                if parsed.season == pair[0].season and [row.number for row in pair] == [2 * source - 1, 2 * source]:
                    support[top.series_id, pair[0].season].add(source)
        threshold = min(3, len(prepared))
        groups = {scope_key: len(releases) for scope_key, releases in support.items()
                  if len(releases) >= threshold}
        return [self.rank(parsed, [
            *(replace(row, corroboration=len(support.get((row.series_id, parsed.season), ())))
              for row in titles),
            *self.numbered_candidates(parsed, scope, groups),
        ], scope) for parsed, titles in prepared]
