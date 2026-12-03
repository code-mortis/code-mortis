"""Server-owned review and graph exclusions. Security scanners use their own policy."""

import re
from fnmatch import fnmatchcase

from mortis_engine.review import file_policy as engine_policy

# Mandatory exclusions come from Mortis Engine, so App graph requests pass the engine contract validation.
VERSION = 3
EXCLUDED_DIRS = engine_policy.EXCLUDED_DIRS
EXTENSIONS = engine_policy.EXTENSIONS
NAMES = engine_policy.NAMES
MANDATORY = engine_policy.MANDATORY
# Review text scope is independent of the structural parser's capabilities.
TEXT_CONTEXT = engine_policy.TEXT_CONTEXT


SOURCE_PATTERN_CHARS = 4000
# Effective settings join organization and repository patterns; only server-built merges use this bound.
MERGED_PATTERN_CHARS = 2 * SOURCE_PATTERN_CHARS + 1


def patterns(value="", *, limit=SOURCE_PATTERN_CHARS):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"Additional file exclusions must be at most {limit:,} characters.")
    result = sorted({p.strip() for p in re.split(r"[,\n]", value) if p.strip()})
    if any(p.startswith("!") for p in result):
        raise ValueError("Additional file exclusions only remove files; inclusion overrides are not allowed.")
    return result


def effective_settings(repo):
    """Repository settings with organization exclusions and background added before the repository's own.

    Read live file policy and project context through this function, never from repo.settings directly.
    """
    settings = dict(repo.settings or {})
    inherited = getattr(repo, "organization_context", None) or {}
    for key, separator in (("exclusions", "\n"), ("background", "\n\n")):
        parts = [value for value in (inherited.get(key, ""), settings.get(key, "")) if value and value.strip()]
        settings[key] = separator.join(parts)
    return settings


def policy(settings):
    return {"version": VERSION, "exclusions": patterns(settings.get("exclusions", ""), limit=MERGED_PATTERN_CHARS)}


def matches(path, pattern):
    return (fnmatchcase(path, pattern) or (pattern.startswith("**/") and fnmatchcase(path, pattern[3:]))
            or path.startswith(pattern.rstrip("/") + "/"))


def additionally_excluded(path, rules):
    return any(matches(path, pattern) for pattern in (rules or {}).get("exclusions", []))


def excluded(path, rules=None):
    return engine_policy.excluded(path) or additionally_excluded(path, rules)


def review_rules(options):
    rules = dict(options.get("rules") or {})
    rules["exclude"] = [*rules.get("exclude", []), *MANDATORY, *patterns(options.get("exclusions", ""), limit=MERGED_PATTERN_CHARS)]
    rules["include"] = [*rules.get("include", []), *TEXT_CONTEXT]
    return rules
