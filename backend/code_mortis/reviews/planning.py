"""Deterministic PR assignments from pinned Git objects; repository code is never executed."""

import json
import re
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

from mortis_engine.review import assessment_policy
from mortis_engine.review import engine as native_engine
from mortis_engine.review import planning as native

from code_mortis.core import file_policy, source
from code_mortis.core.errors import engine_stopped

# A run saves this marker. Mortis Engine plans and runs the analysis of a run that has it (v3).
VERSION = "mortis-pr-plan/v3"
EARLIER_FLOW_MESSAGE = "This review was saved by an earlier review workflow and cannot continue. Start a new review."
TRUSTED_RULE_PATH = ".opencodereview/rule.json"
MAX_TRUSTED_RULE_BYTES = 512 * 1024
# Engine policies that the App planner and review loop cannot run yet. A new run saves them as off,
# so an Engine upgrade cannot turn one on in a saved run. Remove an entry when the App adopts the policy.
UNSUPPORTED_POLICIES = ("_affected_caller_policy", "_assessment_attribution", "_assessment_history_policy",
                        "_assessment_task_key_policy", "_evidence_policy", "_source_line_policy",
                        "_validation_recovery_policy")


def engine_options(options, **extra):
    """Saved run settings as Engine workflows read them.

    The Engine turns some policies on when a run has no marker. An App run without the marker predates
    the policy, so the policy stays off for it.
    """
    return {**dict.fromkeys((*UNSUPPORTED_POLICIES, "_test_target_policy")), **options,
            "_trusted_rule_path": TRUSTED_RULE_PATH, **extra}
DEFAULT_UNIT_BYTES = 49152
# Engine 0.1.16 review-tests/v1: new runs pin this marker in their settings and review test files.
# Runs without it keep the default test omissions below.
TEST_TARGET_POLICY = native.TEST_TARGET_POLICY
DEFAULT_TEST_PATTERNS = native.DEFAULT_TEST_PATTERNS
DEFAULT_PATTERNS = native.DEFAULT_PATTERNS
RULES_VERSION = native.RULES_VERSION
CODE_SUFFIXES = native.CODE_SUFFIXES
DEFAULT_DIRS = native.DEFAULT_DIRS
fingerprint = native.fingerprint
SelectedFile = native.SelectedFile


def system_rule(path, prompt_version=native_engine.PROMPT_VERSION):
    return assessment_policy.review_rule(path, prompt_version=prompt_version)


def unit_byte_limit(prompt_token_ceiling):
    # Leave room for framing/escaping; the gateway checks the actual encoded request.
    return (max(1024, min(DEFAULT_UNIT_BYTES, (prompt_token_ceiling - 8192) // 2))
            if prompt_token_ceiling is not None else DEFAULT_UNIT_BYTES)


MAX_RULE_ALTERNATIVES = 256


def _brace_patterns(pattern, *, check=None):
    """Expand bounded alternatives without evaluating shell syntax."""
    pending, result = [pattern], []
    while pending:
        if check is not None:
            check()
        value = pending.pop(0)
        match = re.search(r"\{([^{}]*)\}", value)
        if not match:
            result.append(value)
        else:
            pending.extend(value[:match.start()] + choice + value[match.end():]
                           for choice in match[1].split(","))
        if len(pending) + len(result) > MAX_RULE_ALTERNATIVES:
            raise ValueError("Review rule glob has too many alternatives.")
    return result


def rule_matches(path, pattern, *, check=None):
    """Rule globs are case insensitive; * stays within one path component."""
    parts = path.lower().split("/")
    for expanded in _brace_patterns(pattern.lower(), check=check):
        components = expanded.split("/")

        pending, visited = [(0, 0)], set()
        while pending:
            if check is not None:
                check()
            index, offset = pending.pop()
            if (index, offset) in visited:
                continue
            visited.add((index, offset))
            if offset == len(components):
                if index == len(parts):
                    return True
            elif components[offset] == "**":
                pending.append((index, offset + 1))
                if index < len(parts):
                    pending.append((index + 1, offset))
            elif index < len(parts) and fnmatchcase(parts[index], components[offset]):
                pending.append((index + 1, offset + 1))
    return False


def _rule_layer(value, *, check=None):
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError("Review rule configuration must be an object.")
    result = {"rules": value.get("rules") or [], "include": value.get("include") or [],
              "exclude": value.get("exclude") or []}
    if (not isinstance(result["rules"], list)
            or any(not isinstance(result[key], list) or any(not isinstance(p, str) for p in result[key])
                   for key in ("include", "exclude"))):
        raise ValueError("Review rules require lists of rules and glob patterns.")
    entries = []
    for entry in result["rules"]:
        if (not isinstance(entry, dict) or not isinstance(entry.get("path", ""), str)
                or not isinstance(entry.get("rule", ""), str)
                or type(entry.get("merge_system_rule", False)) is not bool):
            raise ValueError("Invalid project review rule entry.")
        entries.append({"path": entry.get("path", ""), "rule": entry.get("rule", ""),
                        "merge_system_rule": entry.get("merge_system_rule", False)})
    result["rules"] = entries
    for pattern in [*result["include"], *result["exclude"], *(e["path"] for e in entries)]:
        rule_matches("validation", pattern, check=check)
    return result


def load_rules(repo, env, base_sha, options, stopped):
    """Read inert rules only from the trusted base; never consult a worker's home."""
    # A stop is not a missing rule: it must reach the caller, so it is raised as the App signal.
    return native.load_rules(repo, env, base_sha, engine_options(options), lambda: engine_stopped(stopped))


def load_legacy_rules(base_sha, options, entry_at, read_at, *, check=None):
    """The rules of `native.load_rules`, read through the caller's accessors (the rule preview reads GitHub)."""
    warnings, layers, inputs = [], [], []
    custom = _rule_layer(options.get("rules"), check=check)
    path = TRUSTED_RULE_PATH
    entry = entry_at(path)
    project = {}
    if entry:
        if entry["size"] > MAX_TRUSTED_RULE_BYTES:
            raise ValueError("Trusted-base review configuration exceeds 512 KiB.")
        content = read_at(path, entry)
        inputs.append({"path": path, **entry})
        project = json.loads(content)
    resolved_bytes = len(json.dumps([custom, project], ensure_ascii=False).encode())
    for layer in (custom, _rule_layer(project, check=check)):
        for item in layer["rules"]:
            text = item["rule"]
            if "\n" not in text and " " not in text and PurePosixPath(text).suffix.lower() in {".md", ".txt", ".markdown"}:
                try:
                    source.repository_path(text)
                    # Dedicated trusted rules are allowed, but cannot read arbitrary secret/instruction paths.
                    policy_path = text.removeprefix(".opencodereview/")
                    policy = file_policy.policy(options)
                    if (file_policy.excluded(policy_path, policy)
                            or any(file_policy.matches(text, pattern) for pattern in policy["exclusions"])
                            or any(rule_matches(text, pattern, check=check) for pattern in custom["exclude"])):
                        raise ValueError("Rule reference is excluded by repository policy.")
                    reference = entry_at(text)
                    if not reference or reference["size"] > MAX_TRUSTED_RULE_BYTES:
                        raise ValueError("Rule reference is missing or exceeds 512 KiB.")
                    resolved_bytes += reference["size"]
                    if resolved_bytes > MAX_TRUSTED_RULE_BYTES:
                        raise ValueError("Resolved review rules exceed 512 KiB.")
                    item["rule"] = read_at(text, reference).rstrip("\n")
                    inputs.append({"path": text, **reference})
                except ValueError:
                    item["rule"] = ""
                    raise ValueError(f"Trusted-base review rule reference {text!r} is unavailable or prohibited.") from None
        layers.append(layer)
        if len(json.dumps(layers, ensure_ascii=False).encode()) > MAX_TRUSTED_RULE_BYTES:
            raise ValueError("Resolved trusted-base review rules exceed 512 KiB.")
    result = {"version": RULES_VERSION, "base_sha": base_sha, "layers": layers, "inputs": inputs,
              "warnings": warnings}
    return {**result, "digest": fingerprint(result)}


def allowed_path(path, options, rules):
    """True when the Engine planner admits the path as a review target."""
    return native.allowed_path(path, engine_options(options), rules)


def allowed_context(repo, env, base_sha, head_sha, paths, options, stopped, *, rules=None):
    return native.allowed_context(repo, env, base_sha, head_sha, paths, engine_options(options),
                                  lambda: engine_stopped(stopped), rules=rules)


def _legacy_match(path, rules, *, check):
    for origin, layer in zip(("legacy_settings", "trusted_base"), rules["layers"], strict=True):
        for entry in layer["rules"]:
            if ((entry["rule"] or entry["merge_system_rule"]) and rule_matches(path, entry["path"], check=check)):
                return origin, entry
    return None, None


def _target_matches(path, rule, *, check):
    files = rule.get("files", ())
    globs = rule.get("globs", ())
    legacy_glob = rule["glob"]
    return (not (files or globs or legacy_glob) or path in files
            or bool(legacy_glob and rule_matches(path, legacy_glob, check=check))
            or any(rule_matches(path, glob, check=check) for glob in globs))


def matching_custom_rules(path, review_rules, *, check=None):
    return ((index, rule) for index, rule in enumerate(review_rules)
            if rule["active"] and _target_matches(path, rule, check=check))


def resolve_rules(path, legacy, review_rules=(), *, sources=(), check=None, prompt_version=native_engine.PROMPT_VERSION):
    origin, old = _legacy_match(path, legacy, check=check)
    active = list(matching_custom_rules(path, review_rules, check=check))
    instructions, matches = [], []
    if active or old is None or old["merge_system_rule"]:
        instructions.append(system_rule(path, prompt_version))
        matches.append({"name": "Mortis built-in rule", "source": "mortis", "glob": ""})
    if old is not None:
        instructions.append(old["rule"])
        matches.append({"name": "Legacy review rule", "source": origin, "glob": old["path"]})
    for index, rule in active:
        instructions.append(rule["instructions"])
        matches.append({"name": rule["name"], "source": sources[index] if index < len(sources) else "repository",
                        "glob": rule["glob"],
                        **{key: rule[key] for key in ("files", "globs") if rule.get(key)}})
    return "\n\n".join(filter(None, instructions)), matches


def rule_for(path, rules, review_rules=(), *, prompt_version=native_engine.PROMPT_VERSION):
    return resolve_rules(path, rules, review_rules, prompt_version=prompt_version)[0]


_changes = native._changes


def plan_review(repo, env, base_sha, head_sha, merge_base, options, stopped, *,
                max_unit_bytes=DEFAULT_UNIT_BYTES, prompt_version=native_engine.PROMPT_VERSION, **bounds):
    """Plan the review with Mortis Engine. The App supplies its rule store and keeps one file in each batch.

    `bounds` are the byte limits of the Engine planner (`max_batch_bytes`, `max_source_bytes`).
    """
    def check():
        return engine_stopped(stopped)

    settings = engine_options(options)
    rules = native.load_rules(repo, env, base_sha, settings, check)
    review_rules = options.get("review_rules", [])
    if review_rules:
        # The digest also covers the review rules of the run, so a rule change gives new unit and plan identities.
        rules = {**rules, "digest": fingerprint({"legacy": rules["digest"], "review_rules": review_rules})}
    return native.plan_review(
        repo, env, base_sha, head_sha, merge_base, settings, check, max_unit_bytes=max_unit_bytes, rules=rules,
        instructions_for=lambda path: rule_for(path, rules, review_rules, prompt_version=prompt_version),
        batch_by_file=True, **bounds)
