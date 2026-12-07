import json
import re

from app.domain import Rule


def rule_values(offset, span, explicit):
    offset, span = int(offset), int(span)
    if not -2000 <= offset <= 2000 or not 1 <= span <= 8:
        raise ValueError("Offset must be within ±2000 and span within 1–8")
    mapping = json.loads(explicit or "{}")
    if not isinstance(mapping, dict) or len(mapping) > 100:
        raise ValueError("Explicit mappings must be a JSON object with at most 100 entries")
    for source, targets in mapping.items():
        if (not re.fullmatch(r"0|[1-9][0-9]{0,3}", source)
                or not isinstance(targets, list) or not 1 <= len(targets) <= 8
                or any(type(n) is not int or not 0 <= n <= 9999 for n in targets)
                or len(set(targets)) != len(targets)):
            raise ValueError("Use a JSON object such as {\"7\":[13,14]} with unique target numbers")
    return offset, span, mapping


def rule_from_plan(plan, instance, offset, span, explicit):
    values = rule_values(offset, span, explicit)
    operations = plan["operations"]
    scopes = set()
    for operation in operations:
        parsed = operation["evidence"]["parsed"]
        numbers = parsed["numbered"] or parsed["absolute"]
        scheme = "seasonal" if parsed["season"] is not None else "absolute"
        fingerprint = f"{scheme}:{parsed['group']}" if parsed["group"] else ""
        seasons = {target["season"] for target in operation["targets"]}
        if not fingerprint or len(numbers) != 1 or len(seasons) != 1:
            raise ValueError("Remembering a rule requires a named release group, one source number and one target season")
        season = next(iter(seasons))
        if parsed["season"] is not None and parsed["season"] != season:
            raise ValueError("A seasonal rule requires matching source and target season scope")
        scopes.add((operation["series_id"], operation["tvdb_id"], season, fingerprint))
    if len(scopes) != 1:
        raise ValueError("Choose an approved plan with one series, season and release convention")
    rule = Rule(instance, *next(iter(scopes)), *values)
    validate_evidence(rule, plan)
    return rule


def validate_evidence(rule, plan):
    for operation in plan["operations"]:
        parsed = operation["evidence"]["parsed"]
        source = (parsed["numbered"] or parsed["absolute"])[0]
        if rule.episode_numbers(source) != tuple(row["number"] for row in operation["targets"]):
            raise ValueError(f"Rule preview differs from the approved mapping for source {source}")
