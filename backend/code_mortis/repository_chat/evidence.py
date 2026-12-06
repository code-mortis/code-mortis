"""Build a bounded evidence set from one repository's authorized saved data."""

import json
import re
from collections import Counter, defaultdict
from pathlib import PurePosixPath
from typing import get_args

from mortis_engine.llm_http import MAX_REQUEST_BYTES
from mortis_engine.security_scans.engine import dependency_target_type
from sqlalchemy import String, any_, case, cast, func, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import aliased

from code_mortis.code_graph import retrieval, service, store
from code_mortis.code_graph.explorer import source_redactor
from code_mortis.core import file_policy
from code_mortis.core.errors import engine_stopped
from code_mortis.integrations import comparison, github
from code_mortis.models import (
    Activity,
    CodeGraphSymbol,
    Finding,
    Occurrence,
    PullRequest,
    Repository,
    ReviewCandidate,
    ReviewRun,
    SecurityActivity,
    SecurityFinding,
    SecurityOccurrence,
    SecurityScan,
)
from code_mortis.repository_chat.planning import ON_REQUEST_KINDS, EvidenceKind
from code_mortis.reviews import analytics
from code_mortis.reviews import rules as review_rules
from code_mortis.schemas.analytics import AnalyticsFilters
from code_mortis.schemas.code_graph import CodeGraphLimits
from code_mortis.schemas.common import ChatSettings, SummaryResult
from code_mortis.schemas.repository_chat import ChatSource
from code_mortis.security_scans.analytics import security

TERMS = re.compile(r"[\w./-]+")
PULL_NUMBERS = re.compile(r"(?:#|\b(?:pr|pull(?: request)?)\s+)([1-9][0-9]{0,8})\b", re.I)
SEVERITY_LEVELS = ("critical", "high", "medium", "low", "info")
LINE_RANGE = re.compile(r"[Ll]?([1-9]\d{0,8})(?:-[Ll]?([1-9]\d{0,8}))?")
STOP_WORDS = frozenset("""
    about after all and are based can chart charts code could create describe diagram diagrams does explain
    feature features file files findings flow for from give have how into make most new plan please repo
    repository review reviews scan scans should show tell than that the their them then there these this
    through use using want what when where which who why will with would you your como con del donde
    esta este estos los para por puedes que una uno
""".split())


def search_terms(question, requested=()):
    asked = TERMS.findall(question)
    asked.sort(key=lambda term: not any(mark in term for mark in "/._-") and term.islower())
    quoted = re.findall(r"`([^\r\n`]+)`", question)
    requested = requested[:4]
    expanded = [part for term in requested for part in TERMS.findall(term)[:3]]
    candidates = [*requested, *quoted, *asked, *expanded]
    ordered = (term.strip().removeprefix("./").lstrip("/-").rstrip(" ./-").casefold()
               for term in candidates if "\x00" not in term)
    return tuple(dict.fromkeys(term for term in ordered if 2 <= len(term) <= 240 and term not in STOP_WORDS))[:16]


def graph_lookup(question, terms, repository):
    # Retain literal identifiers even if the model translates the rest of the question.
    literals = re.findall(r"`([^`\r\n]+)`", question)
    literals.extend(term for term in TERMS.findall(question) if "/" in term or "_" in term or re.search("[a-z][A-Z]", term))
    paths = []
    passages = defaultdict(list)
    name = repository.rsplit("/", 1)[-1]
    name_words = set(re.findall(r"[^\W_]+", name.casefold()))
    for term in dict.fromkeys([*terms, *literals]):
        # The project name is implicit in every lookup. Expanding it into loose tokens
        # can make an overview retrieve every file under the project's package directory.
        if set(re.findall(r"[^\W_]+", term.casefold())) == name_words:
            continue
        path, _, needle = term.partition("::")
        if not needle and (location := re.fullmatch(r"(.+?)[:#]([Ll]?\d+(?:-[Ll]?\d+)?)", path)):
            path, needle = location.groups()
        paths.append(path)
        if path.strip() and needle.strip():
            passages[path.strip().casefold()].append(needle.strip().casefold())
    focused = tuple(dict.fromkeys([*search_terms("", literals), *search_terms("", paths)]))
    return focused or tuple(t for t in search_terms(question) if t not in name_words), passages


def matches(text, terms):
    lower = text.casefold()
    if not lower:
        return 0
    name = lower.rsplit("/", 1)[-1]
    stem = PurePosixPath(name).stem
    parts = set(re.split(r"[\W_]+", lower))
    return sum(12 if term == lower else 8 if term in (name, stem) else 4 if term in parts
               else 1 if term in lower else 0 for term in terms)


def term_match(terms, *columns):
    return or_(*(column.icontains(term, autoescape=True) for column in columns for term in terms[:6]))


def clean(redact, value, limit):
    if not isinstance(value, str):
        return ""
    return redact(value).replace("\x00", "").encode()[:limit].decode(errors="ignore")


def visible_path(path, redact, *policies):
    return allowed_path(path, policies) and redact(path) == path


def allowed_path(path, rules, *, dependency=False):
    if not isinstance(path, str) or not 1 <= len(path) <= 2000:
        return False
    if not any(file_policy.excluded(path, policy) for policy in rules):
        return True
    if not dependency:
        return False
    # A deterministic scanner can report metadata for a lockfile, whose source stays excluded.
    file = PurePosixPath(path)
    return (file.as_posix() == path and dependency_target_type(file.name)
            and not file_policy.excluded(str(file.with_name("dependency-manifest")))
            and not any(file_policy.additionally_excluded(path, policy) for policy in rules))


SEARCH_FILES = 12


def evidence_capacity(settings):
    return min(settings.max_evidence_bytes or MAX_REQUEST_BYTES, MAX_REQUEST_BYTES)


class Evidence:
    def __init__(self, redact, settings=None):
        self.settings = settings or ChatSettings()
        self.redact = redact
        self.items = {}
        self.sources = []
        self.remaining = evidence_capacity(self.settings) - 2

    def add(self, kind, label, data, **reference):
        source = ChatSource(id=f"source-{len(self.sources) + 1}", kind=kind,
                            label=clean(self.redact, label, 320), **reference)
        payload = {**source.model_dump(exclude_none=True), **data}
        size = len(json.dumps(payload, ensure_ascii=False).encode()) + len(source.id) + 6
        if size > self.remaining and kind == "code" and (excerpt := payload.get("source")):
            # A long named function can exceed the remaining evidence budget. Keep
            # the readable prefix and its true line range when it still fits.
            prefix = excerpt["text"].encode()[:2600].decode(errors="ignore")
            if len(prefix) < len(excerpt["text"]):
                payload["source"] = {**excerpt, "text": prefix,
                    "end_line": excerpt["start_line"] + prefix.count("\n") - prefix.endswith("\n")}
                size = len(json.dumps(payload, ensure_ascii=False).encode()) + len(source.id) + 6
        if size > self.remaining:
            return
        self.remaining -= size
        self.items[source.id] = payload
        self.sources.append(source)


DIFF_SHARE = 0.6
MAX_PATCH_BYTES = 6000
MAX_LISTED_FILES = 150


def scope_label(chat):
    return f"PR #{chat.pull_number}" if chat.pull_number is not None else f"branch {chat.branch}"


def add_diff(evidence, chat, repo, terms, scope):
    """The pull request or branch changes at the chat's immutable base and head, under the file policy."""
    label = scope_label(chat)
    try:
        merge_base, files, truncated = comparison.load(repo.id, repo.installation_id, repo.full_name,
                                                       chat.base_sha, chat.commit_sha, chat.pull_number)
    except (github.GitHubError, ValueError):
        evidence.add("context", f"Changes in {label}", {
            "scope": "GitHub could not provide these changes; answer from other evidence and say the changes were unavailable",
        }, revision=chat.commit_sha)
        return
    # Both sides of a rename must be visible; a masked or excluded path never reaches the model.
    visible = [(info, patch) for info, patch in files
               if scope(info.path) and (not info.previous_path or scope(info.previous_path))]
    evidence.add("context", f"Changes in {label}", {
        "scope": f"{label} at head {chat.commit_sha} against merge base {merge_base}; diff sources are the changed hunks",
        "changed_files": len(visible), "files_excluded_by_policy": len(files) - len(visible),
        "comparison_truncated": truncated, "listed_files_truncated": len(visible) > MAX_LISTED_FILES,
        "files": [{"path": info.path, "change": info.change, "additions": info.additions, "deletions": info.deletions}
                  for info, _ in visible[:MAX_LISTED_FILES]],
    }, revision=chat.commit_sha)
    floor = evidence.remaining - int(evidence.remaining * DIFF_SHARE)
    ranked = sorted(visible, key=lambda pair: -matches(pair[0].path, terms))
    for info, patch in ranked:
        if evidence.remaining <= floor:
            break
        if not patch:
            continue
        evidence.add("diff", info.path, {
            "change": info.change, "previous_path": info.previous_path,
            "patch": clean(evidence.redact, patch, MAX_PATCH_BYTES),
            "patch_truncated": len(patch.encode()) > MAX_PATCH_BYTES,
        }, path=info.path, revision=chat.commit_sha)


def indexed(db, chat, actor):
    if not chat.graph_enabled:
        return None, {}, "disabled"
    request = retrieval.GraphQuery(repository_id=chat.repository_id, commit_sha=chat.commit_sha, operation="status")
    row = retrieval.snapshot(db, request, actor.id)
    if not row or row.status not in service.USABLE:
        return None, {}, row.status if row else "unavailable"
    # Scan exclusions withhold source from chat evidence, as they do for the diff and findings.
    scan_policy = file_policy.policy(db.get(Repository, chat.repository_id).scan_settings)
    files = {path: file for path, file in retrieval.visible_files(db, row).items() if not file_policy.excluded(path, scan_policy)}
    return row, files, row.status


def priority(path):
    name = PurePosixPath(path).name.lower()
    if name.startswith("readme"):
        return 0
    if name in {"main.py", "main.ts", "main.tsx", "index.ts", "app.py", "app.ts", "app.tsx",
                "pyproject.toml", "package.json", "go.mod", "cargo.toml", "architecture.md"}:
        return 1
    if any(part in {"test", "tests", "__tests__", "fixtures"} for part in PurePosixPath(path).parts[:-1]):
        return 3
    return 2


def graph_matches(db, row, files, terms, redact, limit):
    symbols = {}
    if terms and files:
        name = CodeGraphSymbol.name
        exact_match = func.lower(name).in_(terms)
        symbol_query = select(CodeGraphSymbol).where(
            CodeGraphSymbol.snapshot_id == row.id, or_(exact_match, term_match(terms, name)))
        exact = case((exact_match, 0), else_=1)
        term_rank = case(*[(name.icontains(term, autoescape=True), index) for index, term in enumerate(terms[:6])],
                         else_=len(terms))
        candidates = db.scalars(symbol_query.order_by(exact, term_rank, CodeGraphSymbol.file_path, CodeGraphSymbol.start_byte)
                                .limit(80))
        for symbol in candidates:
            if symbol.file_path in files and redact(symbol.name) == symbol.name:
                symbols.setdefault(symbol.file_path, []).append(symbol)
    path_scores = {}
    exact_paths = set()
    for path in files:
        definitions = symbols.get(path, ())
        strongest = max((matches(symbol.name, terms) for symbol in definitions), default=0)
        path_scores[path] = matches(path, terms) * 2 + strongest
        if (path.casefold() in terms or PurePosixPath(path).name.casefold() in terms
                or any(symbol.name.casefold() in terms for symbol in definitions)):
            exact_paths.add(path)
    # Add matching paths and repository entry points. An unlimited setting does not make
    # every unrelated file useful evidence for the current question.
    relevant = [path for path in files if path_scores[path] or priority(path) < 2]
    ordered = sorted(relevant or files, key=lambda path: (path not in exact_paths, -path_scores[path],
                                                           priority(path), path.count("/"), path))
    chosen = []
    for path in ordered:
        if visible_path(path, redact, row.policy):
            chosen.append(path)
            if len(chosen) == limit:
                break
    return chosen, symbols


def catalog(db, chat, actor, question):
    repo = db.get(Repository, chat.repository_id)
    redact = source_redactor(db, actor, repo)
    row, files, status = indexed(db, chat, actor)
    data = {"repository": clean(redact, repo.full_name, 250), "revision": chat.commit_sha, "graph_status": status}
    if row:
        paths, symbols = graph_matches(db, row, files, search_terms(question), redact, 18)
        data["indexed_file_count"] = len(files)
        data["candidate_files"] = [{"path": path, "symbols": [s.name for s in symbols.get(path, ())][:3]}
                                   for path in paths if len(path.encode()) <= 400]
        build_files = (path for path in sorted(files, key=lambda path: (path.count("/"), path))
                       if path.startswith(".github/workflows/") or PurePosixPath(path).name.lower() in {
                           "contributing.md", "makefile", "justfile", ".gitlab-ci.yml", "jenkinsfile", "compose.dev.yaml"})
        data["build_and_test_files"] = [path for path in build_files
                                        if len(path.encode()) <= 400 and visible_path(path, redact, row.policy)][:24]
    return data


def passage_line(text, needle):
    """Prefer a definition or section heading to an earlier mention of the same text."""
    first = None
    for index, line in enumerate(text.split("\n")):
        stripped = line.lstrip().casefold()
        if stripped.startswith("#") and "-".join(re.findall(r"[\w]+", stripped)) == needle.lstrip("#"):
            return index
        if needle not in stripped:
            continue
        if stripped.startswith(("#", "def ", "async def ", "class ", "function ", "export function ")):
            return index
        if first is None:
            first = index
    return first


def call_spans(lines, name):
    """Find candidate call sites for a named function in the verified file."""
    if not name.isidentifier():
        return
    target = re.compile(r"(?<!\w)" + re.escape(name) + r"\s*\(", re.I)
    definition = re.compile(r"(?:\b(?:def|function|fn|func|class)\s+)$", re.I)
    count = 0
    for index, line in enumerate(lines):
        text = line.decode()
        if text.lstrip().startswith(("#", "//", "/*", "*")):
            continue
        if any(not definition.search(text[:match.start()]) for match in target.finditer(text)):
            yield max(0, index - 3), min(len(lines), index + 9)
            count += 1
            if count == 3:
                break


def source_excerpts(row, files, paths, symbols, terms, redact, stopped, max_file_bytes=None, *, cited_lines=None, passages=None):
    root = store.directory(row.repository_id)
    limits = CodeGraphLimits.model_validate(row.policy.get("limits", {}))
    bytes_left = limits.max_source_bytes
    file_limit = min(limits.max_file_bytes, max_file_bytes or limits.max_file_bytes)
    results = {}
    with store.locked(shared=True):
        if store.git(root, "rev-parse", store.reference(row.id), stopped=stopped).strip().decode() != row.commit_sha:
            return results
        tree = store.tree(root, row.commit_sha, stopped=stopped)
        for path in paths:
            file, entry = files[path], tree.get(path)
            if (not entry or entry[:2] not in {("100644", "blob"), ("100755", "blob")}
                    or entry[2:] != (file.blob_sha, file.size_bytes)
                    or file.size_bytes > min(file_limit, bytes_left)):
                continue
            bytes_left -= file.size_bytes
            try:
                raw = store.read_blob(root, file.blob_sha, file.size_bytes, stopped=stopped,
                                      max_bytes=limits.max_file_bytes)
                decoded = raw.decode()
            except (ValueError, OSError):
                continue
            # Check the complete file before slicing. A byte or line limit can split a credential.
            if "\x00" in decoded or redact(decoded) != decoded.replace("\r\n", "\n"):
                continue
            selections = sorted(symbols.get(path, ()), key=lambda symbol: -matches(symbol.name, terms))
            lines = raw.split(b"\n")
            spans = {n - 1: None for n in (cited_lines or {}).get(path, ()) if n and 1 <= n <= len(lines)}
            for needle in (passages or {}).get(path.casefold(), ()):
                if location := LINE_RANGE.fullmatch(needle):
                    first, last = int(location[1]), int(location[2] or location[1])
                    if first <= last and first <= len(lines):
                        spans[first - 1] = min(last, len(lines))
                elif needle.startswith("calls:"):
                    spans.update(call_spans(lines, needle.removeprefix("calls:")))
                elif found := [s for s in selections if s.name.casefold() == needle]:
                    for symbol in found:
                        spans[symbol.start_line - 1] = symbol.end_line
                elif (hit := passage_line(decoded, needle)) is not None:
                    spans.setdefault(hit, None)
            if not spans and selections:
                symbol = selections[0]
                spans[symbol.start_line - 1] = symbol.end_line if symbol.name.casefold() in terms else None
            if not spans:
                hit = next((i for i, line in enumerate(decoded.split("\n", 4000)[:4000])
                            if matches(line[:800], terms)), 0)
                spans[max(0, hit - 3)] = None
            for start, end in spans.items():
                raw_excerpt = b"\n".join(lines[start:end]) if end is not None else b"\n".join(lines[start:start + 80])[:2600]
                excerpt = raw_excerpt.decode(errors="ignore")
                if excerpt:
                    start_byte = sum(len(line) + 1 for line in lines[:start])
                    end_line = start + 1 + excerpt.count("\n") - excerpt.endswith("\n")
                    results.setdefault(path, []).append({"start_line": start + 1, "end_line": end_line,
                        "start_byte": start_byte, "text": excerpt, "excerpt": True})
    return results


def add_graph(db, evidence, chat, row, files, status, terms, stopped, *, cited=(), passages=None):
    summary = {"status": status, "capabilities": retrieval.CAPABILITIES, "limits": retrieval.GAPS}
    if not row:
        evidence.add("graph", "Code graph availability", summary, revision=chat.commit_sha)
        return
    # "No limit" keeps the total open across the research pass, but one search reads at most SEARCH_FILES.
    limit = evidence.settings.max_files or SEARCH_FILES
    paths, symbols = graph_matches(db, row, files, terms, evidence.redact, limit)
    if passages:
        file_names = {path.casefold() for path in paths} & passages.keys()
        needles = {needle for name in file_names for needle in passages[name]}
        for symbol in db.scalars(select(CodeGraphSymbol).where(CodeGraphSymbol.snapshot_id == row.id,
                func.lower(CodeGraphSymbol.file_path).in_(file_names), func.lower(CodeGraphSymbol.name).in_(needles))
                .order_by(CodeGraphSymbol.file_path, CodeGraphSymbol.start_byte)):
            if (symbol.name.casefold() in passages[symbol.file_path.casefold()] and evidence.redact(symbol.name) == symbol.name
                    and symbol not in symbols.get(symbol.file_path, ())):
                symbols.setdefault(symbol.file_path, []).append(symbol)
    cited_lines = defaultdict(list)
    for source in cited:
        path = source["path"]
        if path in files and source.get("revision") == row.commit_sha and visible_path(path, evidence.redact, row.policy):
            cited_lines[path].append(source.get("line"))
    if cited_lines:
        paths = list(dict.fromkeys([*cited_lines, *paths]))[:evidence.settings.max_files]
    result = {"items": [], "truncated": False}
    if paths:
        query = retrieval.GraphQuery(repository_id=chat.repository_id, commit_sha=chat.commit_sha,
                                     operation="dependencies", paths=paths[:retrieval.MAX_SOURCE_FILES], direction="both", depth=1, limit=24)
        retrieval.dependencies(db, row, query, files, result)
    links = [{"from": item["path"], "to": item["target_path"], "line": item["start_line"],
              "provenance": item["provenance"]}
             for item in result["items"] if all(visible_path(item[key], evidence.redact, row.policy)
                 and len(item[key].encode()) <= 400 for key in ("path", "target_path"))]
    if paths and terms:
        related = [link["to"] if link["from"] in paths else link["from"] for link in links
                   if (link["from"] in paths) != (link["to"] in paths)]
        # Use one excerpt for a verified neighbor of the strongest result when possible.
        neighbor = next((path for path in related if any(
            {link["from"], link["to"]} == {paths[0], path} for link in links)), None)
        if (neighbor and len(paths) == limit and paths[-1] not in cited_lines
                and not matches(paths[-1], terms) and not symbols.get(paths[-1])):
            paths[-1] = neighbor
    try:
        excerpts = source_excerpts(row, files, paths, symbols, terms, evidence.redact, stopped,
                                   evidence.settings.max_file_bytes, cited_lines=cited_lines, passages=passages) if paths else {}
    except (ValueError, OSError):
        excerpts = {}  # The pinned metadata remains useful if retained objects are missing or busy.
    coverage = service.coverage(db, row)
    languages = Counter(file.language for file in files.values() if file.language)
    evidence.add("graph", "Code graph", {**summary, "indexed_files": len(files),
        "parse_coverage": coverage.model_dump(include={"complete", "parsed", "partial", "unsupported", "failed", "too_large"}),
        "language_counts": dict(languages.most_common(16)), "imports": links, "imports_sampled": True,
        "source_files_requested": len(paths), "source_files_read": len(excerpts)},
        revision=chat.commit_sha, record_id=row.id)
    for path in paths:
        definitions = [{"name": s.name, "kind": s.kind, "line": s.start_line}
                       for s in sorted(symbols.get(path, ()), key=lambda symbol: -matches(symbol.name, terms))[:5]]
        for excerpt in excerpts.get(path, [None]):
            line = excerpt["start_line"] if excerpt else definitions[0]["line"] if definitions else None
            evidence.add("code", path, {"language": files[path].language, "definitions": definitions,
                "source": excerpt}, path=path, revision=chat.commit_sha, line=line,
                start_byte=excerpt["start_byte"] if excerpt else None)


def validated_coverage(manifest):
    keys = ("selected", "completed", "reused", "failed", "waived")
    if not isinstance(manifest, dict) or any(not isinstance(manifest.get(key), list) for key in keys):
        return None
    ids = {}
    for key in keys:
        rows = manifest[key]
        if any(not isinstance(row, dict) or not isinstance(row.get("item_id"), str)
               or not isinstance(row.get("path"), str) for row in rows):
            return None
        indexed = {row["item_id"]: row["path"] for row in rows}
        if len(indexed) != len(rows):
            return None
        ids[key] = indexed
    reported = {identity: path for key in keys[1:] for identity, path in ids[key].items()}
    if len(reported) != sum(len(ids[key]) for key in keys[1:]) or reported != ids["selected"]:
        return None
    return ids


def review_coverage(manifest, scope):
    ids = validated_coverage(manifest)
    if ids is None:
        return {"status": "unavailable"}
    totals = {key: sum(scope(path) for path in items.values()) for key, items in ids.items()}
    return {"status": "complete" if not totals["failed"] and not totals["waived"] else "incomplete",
            **totals, "scope": "visible items from the saved review coverage manifest"}


def sampled_rows(db, query, limit, byte_limit):
    """Page saved JSON into memory within the input capacity, even with no repository row limit."""
    rows = []
    remaining = byte_limit
    query = query.limit(limit + 1 if limit else None).execution_options(yield_per=16)
    with db.execute(query) as cursor:
        for row in cursor:
            if len(rows) == limit:
                return rows, True
            remaining -= len(json.dumps(tuple(row), ensure_ascii=False, default=str).encode())
            if remaining < 0:
                return rows, True
            rows.append(row)
    return rows, False


def recent_reviews(db, chat, terms, question, limit=None, byte_limit=MAX_REQUEST_BYTES, *, recent_first=False):
    pull_numbers = {int(number) for number in PULL_NUMBERS.findall(question)}
    important = or_(ReviewRun.id.in_(terms), PullRequest.number.in_(pull_numbers))
    match = term_match(terms, PullRequest.title, PullRequest.head_ref) if terms else False
    rank = case((important, 0), (match, 1), (ReviewRun.head_sha == chat.commit_sha, 2), else_=3)
    query = (select(ReviewRun.id, ReviewRun.head_sha, ReviewRun.status,
        ReviewRun.created_at, ReviewRun.finished_at, ReviewRun.report["manifest"]["coverage"].label("coverage"),
        PullRequest.id.label("pr_id"), PullRequest.number, PullRequest.title)
        .join(PullRequest, PullRequest.id == ReviewRun.pr_id)
        .where(PullRequest.repository_id == chat.repository_id)
        .order_by(case((important, 0), else_=1) if recent_first else rank, ReviewRun.created_at.desc(), ReviewRun.id))
    if chat.pr_id:
        query = query.where(PullRequest.id == chat.pr_id)
    return sampled_rows(db, query, limit, byte_limit)[0]


def recent_scans(db, chat, terms, limit=None, byte_limit=MAX_REQUEST_BYTES, *, recent_first=False):
    match = term_match(terms, SecurityScan.branch) if terms else False
    rank = case((SecurityScan.id.in_(terms), 0), (match, 1), (SecurityScan.head_sha == chat.commit_sha, 2), else_=3)
    query = (select(SecurityScan.id, SecurityScan.head_sha, SecurityScan.status,
        SecurityScan.created_at, SecurityScan.finished_at, SecurityScan.branch, SecurityScan.stages, SecurityScan.grade)
        .where(SecurityScan.repository_id == chat.repository_id)
        .order_by(case((SecurityScan.id.in_(terms), 0), else_=1) if recent_first else rank,
                  SecurityScan.created_at.desc(), SecurityScan.id))
    return sampled_rows(db, query, limit, byte_limit)[0]


def scan_progress(stages):
    counters = ("total", "completed", "failed")
    return {stage: {key: value[key] for key in counters if type(value.get(key)) is int and value[key] >= 0}
            for stage in ("analysis", "assessment", "verification")
            if isinstance(value := (stages or {}).get(stage), dict)}


def add_rules(evidence, db, repo):
    # Repository rules only: every chat member can read them, unlike organization and workspace rules.
    scope = ("saved repository custom review rule; reviews of future pull requests apply active rules to matching files, "
             "or to all files when no targets are set. Organization and workspace rules are not included.")
    saved = review_rules.by_repository(db, [repo.id])[repo.id]
    if not saved:
        evidence.add("rule", "Repository custom review rules", {"scope": scope, "rules": []})
    for position, rule in enumerate(saved, 1):
        globs = [*filter(None, [rule.glob]), *rule.globs]
        # Byte limits fit the longest valid values, so a rule change can match the saved rule exactly.
        record = {"name": clean(evidence.redact, rule.name, 600),
                  "instructions": clean(evidence.redact, rule.instructions, 16000),
                  "globs": [clean(evidence.redact, value, 2000) for value in globs],
                  "files": [clean(evidence.redact, value, 4096) for value in rule.files]}
        raw = {"name": rule.name, "instructions": rule.instructions, "globs": globs, "files": rule.files}
        evidence.add("rule", f"Custom review rule {position}: {rule.name}", {
            "scope": scope, "position": position, "rule_id": str(rule.rule_id) if rule.rule_id else None,
            **record, "active": rule.active,
            # A masked rule cannot match its stored text, and an edit would save the mask.
            **({"redacted": True} if record != raw else {}),
        })


def add_runs(evidence, chat, reviews, scans, scope):
    for run in reviews:
        data = {"pull_request": run.number, "pr_id": run.pr_id, "title": clean(evidence.redact, run.title, 200),
                "status": run.status, "created_at": run.created_at.isoformat(),
                "finished_at": run.finished_at.isoformat() if run.finished_at else None,
                "same_revision_as_chat": run.head_sha == chat.commit_sha, "coverage": review_coverage(run.coverage, scope)}
        if data["coverage"]["status"] == "complete" and run.status != "completed":
            data["coverage"]["status"] = "incomplete"
        evidence.add("review", f"Review of PR #{run.number}", data, revision=run.head_sha, record_id=run.id)
    for scan in scans:
        evidence.add("scan", f"Security scan of {scan.branch}", {"branch": clean(evidence.redact, scan.branch, 150),
            "status": scan.status, "created_at": scan.created_at.isoformat(),
            "finished_at": scan.finished_at.isoformat() if scan.finished_at else None,
            "same_revision_as_chat": scan.head_sha == chat.commit_sha, "stage_counts": scan_progress(scan.stages)},
            revision=scan.head_sha, record_id=scan.id)


def add_pull_requests(evidence, db, chat, question):
    """Pull requests named in the question, so an answer can cite one without a saved review."""
    numbers = {int(number) for number in PULL_NUMBERS.findall(question)}
    if not numbers:
        return
    query = select(PullRequest).where(PullRequest.repository_id == chat.repository_id, PullRequest.number.in_(numbers),
                                      PullRequest.ignored.is_(False))
    if chat.pr_id:
        # A pull request chat stays on its own pull request, like its review runs.
        query = query.where(PullRequest.id == chat.pr_id)
    for pr in db.scalars(query.order_by(PullRequest.number).limit(5)):
        evidence.add("context", f"Pull request #{pr.number}", {
            "pull_request": pr.number, "pr_id": pr.id, "title": clean(evidence.redact, pr.title, 200),
            "state": pr.state, "draft": pr.draft,
        }, revision=pr.head_sha)


DETAILED_RUNS = 3
CANDIDATES_PER_RUN = 4
# Rows read per run before the file policy filter keeps CANDIDATES_PER_RUN.
CANDIDATE_SAMPLE = 50


def summary_details(run, scope, redact):
    """The saved pull request summary, without groups that describe excluded or masked files."""
    try:
        result = SummaryResult.model_validate((run.summary or {}).get("result"))
    except ValueError:
        return {}
    groups = [group for group in result.groups if all(scope(path) for path in group.paths)]
    details = {"change_groups": [{"title": clean(redact, group.title, 150), "description": clean(redact, group.description, 600)}
                                 for group in groups]}
    # The narrative can describe any summarized file, and groups need not list them all. Keep it only when
    # every path the review selected (the summary input) is visible.
    selected = validated_coverage(run.coverage)
    if selected is not None and len(groups) == len(result.groups) and all(scope(path) for path in selected["selected"].values()):
        details["narrative"] = clean(redact, result.narrative, 1500)
    return details


def add_run_details(db, evidence, reviews, scans, scope):
    reviews = reviews[:DETAILED_RUNS]
    # Saved reports can be very large; read only the coverage the summary check needs.
    runs = {run.id: run for run in db.execute(select(
        ReviewRun.id, ReviewRun.head_sha, ReviewRun.summary, ReviewRun.progress,
        ReviewRun.report["manifest"]["coverage"].label("coverage"),
    ).where(ReviewRun.id.in_([run.id for run in reviews])))}
    candidates = defaultdict(list)
    # Read only the shown columns of a bounded sample; candidate context can be very large.
    verdict = ReviewCandidate.result["verdict"].as_string()
    position = func.row_number().over(partition_by=ReviewCandidate.run_id, order_by=ReviewCandidate.position)
    sample = (select(ReviewCandidate.run_id, ReviewCandidate.snapshot, ReviewCandidate.result, position.label("rank"))
              .where(ReviewCandidate.run_id.in_(list(runs)), verdict.in_(("rejected", "uncertain"))).subquery())
    query = select(sample.c.run_id, sample.c.snapshot, sample.c.result).where(sample.c.rank <= CANDIDATE_SAMPLE).order_by(
        sample.c.run_id, sample.c.rank)
    for row in db.execute(query):
        verdict = (row.result or {}).get("verdict")
        path = row.snapshot.get("path") if isinstance(row.snapshot, dict) else None
        if scope(path) and len(candidates[row.run_id]) < CANDIDATES_PER_RUN:
            candidates[row.run_id].append({
                "path": path, "verdict": verdict, "severity": severity(row.snapshot),
                "candidate": clean(evidence.redact, row.snapshot.get("content"), 400),
                "assessment": clean(evidence.redact, row.result.get("explanation"), 600),
            })
    for brief in reviews:
        run = runs.get(brief.id)
        if run is None:
            continue
        counts = run.progress.get("assessment") if isinstance(run.progress, dict) else None
        evidence.add("review", f"Review details of PR #{brief.number}", {
            "scope": "saved summary and assessment of this review run; candidates are possible findings that the "
                     "assessment rejected or could not confirm, so they were not reported",
            "pull_request": brief.number, "pr_id": brief.pr_id,
            "summary_status": (run.summary or {}).get("status", "not_applicable"),
            **summary_details(run, scope, evidence.redact),
            "assessment_counts": {key: value for key, value in counts.items() if type(value) is int} if isinstance(counts, dict) else None,
            "unreported_candidates": candidates[run.id],
        }, revision=run.head_sha, record_id=run.id)
    # The sampled rows already hold these columns, so a scan deleted since sampling cannot break the turn.
    for scan in scans[:DETAILED_RUNS]:
        evidence.add("scan", f"Scan details of {scan.branch}", {
            "scope": "saved grade of this security scan; null when the scan assigned none",
            "branch": clean(evidence.redact, scan.branch, 150), "status": scan.status, "grade": scan.grade,
        }, revision=scan.head_sha, record_id=scan.id)


def review_observations(db, chat, reviews, terms, limit=None, byte_limit=MAX_REQUEST_BYTES):
    path = func.coalesce(Occurrence.snapshot["path"].as_string(), Finding.path)
    content = func.coalesce(Occurrence.snapshot["content"].as_string(), Finding.content)
    category = func.coalesce(Occurrence.snapshot["category"].as_string(), Finding.category)
    latest = ReviewRun.id == any_(cast([run.id for run in reviews], ARRAY(String)))
    match = term_match(terms, path, category, content, Finding.id) if terms else False
    query = (select(Occurrence.snapshot, Occurrence.inline_line, Finding.id, Finding.status, Finding.path, Finding.content,
        Finding.last_seen_run_id, ReviewRun.id.label("run_id"), ReviewRun.head_sha, ReviewRun.status.label("run_status"),
        ReviewRun.created_at.label("review_created_at"), PullRequest.id.label("pr_id"), PullRequest.number)
        .select_from(Occurrence)
        .join(Finding, Finding.id == Occurrence.finding_id)
        .join(ReviewRun, (ReviewRun.id == Occurrence.run_id) & (ReviewRun.pr_id == Finding.pr_id))
        .join(PullRequest, PullRequest.id == ReviewRun.pr_id)
        .where(PullRequest.repository_id == chat.repository_id, or_(latest, match))
        .order_by(case((match, 0), (latest, 1), else_=2), ReviewRun.created_at.desc(), Occurrence.id))
    if chat.pr_id:
        # A pull request chat stays on its own pull request, even when a search term matches another one.
        query = query.where(PullRequest.id == chat.pr_id)
    return sampled_rows(db, query, limit, byte_limit)


def scan_observations(db, chat, scans, terms, limit=None, byte_limit=MAX_REQUEST_BYTES):
    path = func.coalesce(SecurityOccurrence.snapshot["path"].as_string(), SecurityFinding.path)
    title = func.coalesce(SecurityOccurrence.snapshot["title"].as_string(), SecurityFinding.title)
    latest = SecurityScan.id == any_(cast([scan.id for scan in scans], ARRAY(String)))
    match = term_match(terms, path, title, SecurityFinding.kind, SecurityFinding.id) if terms else False
    query = (select(SecurityOccurrence.snapshot, SecurityOccurrence.outcome, SecurityFinding.id,
        SecurityFinding.state, SecurityFinding.path, SecurityFinding.kind, SecurityFinding.first_scan_id,
        SecurityFinding.last_scan_id, SecurityScan.id.label("scan_id"), SecurityScan.head_sha, SecurityScan.status)
        .select_from(SecurityOccurrence)
        .join(SecurityFinding, SecurityFinding.id == SecurityOccurrence.finding_id)
        .join(SecurityScan, (SecurityScan.id == SecurityOccurrence.scan_id)
            & (SecurityScan.repository_id == SecurityFinding.repository_id))
        .where(SecurityFinding.repository_id == chat.repository_id, or_(latest, match))
        .order_by(case((match, 0), (latest, 1), else_=2), SecurityScan.created_at.desc(), SecurityOccurrence.id))
    return sampled_rows(db, query, limit, byte_limit)


def completed_paths(run):
    if run.status not in {"completed", "partial"} or (items := validated_coverage(run.coverage)) is None:
        return set()
    return set(items["completed"].values()).difference(
        items["reused"].values(), items["failed"].values(), items["waived"].values(),
    )


def observation_revision(source_sha, run_head):
    revision = run_head if source_sha is None else source_sha
    return revision if isinstance(revision, str) and re.fullmatch(r"[a-f0-9]{40}", revision) else None


ACTIVITY_PER_FINDING = 5


def finding_activity(db, model, ids):
    """The newest status changes and triage reasons per finding, oldest first."""
    if not ids:
        return {}
    rank = func.row_number().over(partition_by=model.finding_id, order_by=(model.created_at.desc(), model.id.desc()))
    rows = select(model, rank.label("rank")).where(model.finding_id.in_(ids)).subquery()
    entity = aliased(model, rows)
    history = defaultdict(list)
    for row in db.scalars(select(entity).where(rows.c.rank <= ACTIVITY_PER_FINDING)
                          .order_by(entity.created_at, entity.id)):
        history[row.finding_id].append(row)
    return history


def activity_entries(rows, redact):
    entries = []
    for row in rows:
        if isinstance(row, Activity):
            entry = {"action": row.action, "by": clean(redact, row.actor, 100), "source": row.source,
                     "reason": clean(redact, row.reason, 400)}
        else:
            detail = row.detail if isinstance(row.detail, dict) else {}
            entry = {"action": row.action, "state": clean(redact, detail.get("state"), 40),
                     "reason": clean(redact, detail.get("reason"), 400)}
        entries.append({**{key: value for key, value in entry.items() if value}, "at": row.created_at.isoformat()})
    return entries


def add_observations(db, evidence, chat, reviews, scan_runs, review_rows, scan_rows, review_scope, scan_scope, *, activity=False):
    review_sample, reviews_truncated = review_rows
    scan_sample, scans_truncated = scan_rows
    reference_reviews = {run.pr_id: run for run in sorted(reviews, key=lambda run: run.created_at)}
    coverage_by_pr = {pr_id: completed_paths(run) for pr_id, run in reference_reviews.items()}
    reviewed = [(row, row.snapshot.get("path", row.path)) for row in review_sample
                if isinstance(row.snapshot, dict) and review_scope(row.path)
                and review_scope(row.snapshot.get("path", row.path))]
    scanned = [(row, row.snapshot.get("path", row.path)) for row in scan_sample
               if isinstance(row.snapshot, dict) and scan_scope(row.path, row.kind)
               and scan_scope(row.snapshot.get("path", row.path), row.snapshot.get("kind", row.kind))]
    evidence.add("context", "Saved finding counts", {
        "scope": "visible saved observations from the sampled runs or search results; one finding can appear in multiple runs",
        "review_observations": len(reviewed), "review_sample_truncated": reviews_truncated,
        "review_by_severity": count_severity(reviewed),
        "scan_observations": len(scanned), "scan_sample_truncated": scans_truncated,
        "scan_by_severity": count_severity(scanned),
        "sampled_review_runs": len(reviews), "sampled_scans": len(scan_runs),
        "finding_lifecycle": "An earlier finding absent from a later review of its file was not observed. "
                             "An unfinished review or missing file coverage leaves the observation unknown. "
                             "Use the explicit current status separately from the recorded observation.",
    }, revision=chat.commit_sha)
    # Avoid repeating a finding in the evidence window. Historical observations remain in their saved runs.
    representatives = list(unique_findings(reviewed))
    scan_representatives = list(unique_findings(scanned))
    review_history = finding_activity(db, Activity, [row.id for row, _ in representatives]) if activity else {}
    scan_history = finding_activity(db, SecurityActivity, [row.id for row, _ in scan_representatives]) if activity else {}
    references = set(db.execute(select(Occurrence.finding_id, Occurrence.run_id).where(
        Occurrence.finding_id == any_(cast([row.id for row, _ in representatives], ARRAY(String))),
        Occurrence.run_id == any_(cast([run.id for run in reference_reviews.values()], ARRAY(String))))))
    for row, path in representatives:
        snapshot = row.snapshot
        reference = reference_reviews.get(row.pr_id)
        observation = "unknown"
        if reference and (row.id, reference.id) in references:
            observation = "observed"
        elif reference and reference.created_at > row.review_created_at and path in coverage_by_pr[row.pr_id]:
            observation = "not_observed"
        line = snapshot.get("start_line")
        line = line if type(line) is int and line > 0 else row.inline_line
        description = clean(evidence.redact, snapshot.get("content"), 1100)
        original = clean(evidence.redact, row.content, 550) if row.content != snapshot.get("content") else None
        evidence.add("review", f"Finding in PR #{row.number} · {path}", {
            "run_revision": row.head_sha, "pull_request": row.number, "current_status": row.status,
            "observation_status": "observed",
            "reference_review_id": reference.id if reference else None,
            "reference_review_status": reference.status if reference else None,
            "reference_review_observation": observation,
            "last_seen_review_id": row.last_seen_run_id, "run_status": row.run_status,
            "severity": severity(snapshot), "category": clean(evidence.redact, snapshot.get("category"), 100),
            "description": description, "original_description": original,
            **({"activity": activity_entries(review_history.get(row.id, ()), evidence.redact)} if activity else {}),
        }, path=path, revision=observation_revision(snapshot.get("source_sha"), row.head_sha),
            record_id=row.run_id, finding_id=row.id, line=line)
    for row, path in scan_representatives:
        snapshot = row.snapshot
        scan_evidence = snapshot.get("evidence")
        scan_evidence = scan_evidence if isinstance(scan_evidence, dict) else {}
        is_secret = row.kind == "secret" or snapshot.get("kind") == "secret"
        title = "Exposed credential finding" if is_secret else clean(evidence.redact, snapshot.get("title"), 200)
        package = {key: clean(evidence.redact, scan_evidence[key], 150)
                   for key in ("package", "installed_version", "fixed_version", "rule_id")
                   if isinstance(scan_evidence.get(key), str)} if row.kind == "dependency" else {}
        evidence.add("scan", title or "Security finding", {
            "run_revision": row.head_sha, "finding_kind": clean(evidence.redact, row.kind, 40),
            "recorded_state": clean(evidence.redact, snapshot.get("state"), 40),
            "current_state": row.state, "outcome": row.outcome, "scan_status": row.status,
            "first_scan_id": row.first_scan_id, "last_scan_id": row.last_scan_id,
            "severity": severity(snapshot), "remediation": "Revoke or rotate the exposed credential and remove it from the repository."
            if is_secret else clean(evidence.redact, scan_evidence.get("remediation"), 700),
            **package,
            **({"activity": activity_entries(scan_history.get(row.id, ()), evidence.redact)} if activity else {}),
        }, path=path, revision=observation_revision(scan_evidence.get("source_sha"), row.head_sha),
            record_id=row.scan_id, finding_id=row.id)


def unique_findings(observations):
    seen = set()
    for row, path in observations:
        if row.id not in seen:
            yield row, path
            seen.add(row.id)
            if len(seen) == 6:
                return


def severity(snapshot):
    value = snapshot.get("severity")
    return value if value in SEVERITY_LEVELS else "unknown"


def count_severity(observations):
    return dict(Counter(severity(row.snapshot) for row, _ in observations))


def current_findings(db, model, repository_id, scope, limit=None):
    if model is Finding:
        query = select(Finding.path, Finding.severity).join(PullRequest).where(
            PullRequest.repository_id == repository_id, Finding.status == "open")
    else:
        query = select(SecurityFinding.path, SecurityFinding.severity, SecurityFinding.kind).where(
            SecurityFinding.repository_id == repository_id, SecurityFinding.state.in_(("open", "accepted_risk")))
    tallies = Counter()
    truncated = False
    rows = db.execute(query.order_by(model.id).limit(limit + 1 if limit else None).execution_options(yield_per=200))
    for index, (path, level, *kind) in enumerate(rows):
        if index == limit:
            truncated = True
            break
        if scope(path, *kind):
            tallies[severity({"severity": level})] += 1
    return {"by_severity": dict(tallies), "total": sum(tallies.values()), "truncated": truncated}


def repository_analytics(db, actor, repo):
    """Summarize the Analytics page data for the chat repository only."""
    filters = AnalyticsFilters(repo=[repo.id])
    scope = analytics.Scope(db, actor, filters, repositories=[repo])
    reports = {"overview": analytics.overview(scope), "reviews": analytics.reviews(scope),
               "usage": analytics.usage(scope), "security": security(db, actor, filters, repositories=[repo])}
    return {
        "scope": "saved analytics for this repository from from_at to to_at; counts ignore chat file exclusions "
                 "and tokens are null when no usage report was recorded",
        "from_at": scope.start.isoformat(), "to_at": scope.end.isoformat(), "bucket": scope.bucket,
        # Categories are model-written text that can come from excluded paths, so only counts leave.
        **{key: report.model_dump(mode="json", exclude={"scope", "repositories", "categories"})
           for key, report in reports.items()},
    }


def collect(db, chat, actor, terms, question, *, stopped=lambda: False, settings=None, kinds=None,
            recent_first=False, cited=()):
    repo = db.get(Repository, chat.repository_id)
    redact = source_redactor(db, actor, repo)
    graph_policy, scan_policy = store.policy(repo), file_policy.policy(repo.scan_settings)

    def allowed(path):
        return allowed_path(path, (graph_policy, scan_policy))

    def scope(path):
        return allowed(path) and redact(path) == path

    def scan_allowed(path, kind):
        return allowed_path(path, (graph_policy, scan_policy), dependency=kind == "dependency")

    def scan_scope(path, kind):
        return scan_allowed(path, kind) and redact(path) == path

    evidence = Evidence(redact, settings)
    settings = evidence.settings
    evidence.add("context", "Repository and chat revision", {
        "repository": clean(redact, repo.full_name, 250),
        "scope": "code and graph evidence use the pinned revision; saved findings include their own revisions",
        **({"chat_focus": f"this chat is about the changes in {clean(redact, scope_label(chat), 300)}; "
                          "the pinned revision is its head"} if chat.base_sha else {}),
    }, revision=chat.commit_sha)
    # Separate limits keep a long organization context from crowding out the repository's own context.
    configured = {**repo.settings, "organization_background": (repo.organization_context or {}).get("background", "")}
    settings_context = {key: value for key, limit in (
        ("project_summary", 900), ("organization_background", 1400), ("background", 2800),
    ) if (value := clean(redact, configured.get(key), limit).strip())}
    if settings_context:
        evidence.add("context", "Configured project context", {
            "scope": "saved repository settings; this description can predate the pinned code revision",
            **settings_context,
        })
    # Analytics and saved rules load only on request so default turns keep their evidence budget for code and findings.
    kinds = set(get_args(EvidenceKind)) - ON_REQUEST_KINDS if kinds is None else set(kinds)
    if "context" in kinds and not settings_context:
        # Without a saved summary, an overview question still needs the README and manifests.
        kinds.add("code")
    if "finding_counts" in kinds:
        evidence.add("context", "Current finding counts", {
            "scope": "repository findings under the current file exclusions; counts with truncated=true are lower bounds. "
                     "For a complete count, each omitted severity has zero findings.",
            "severity_levels": SEVERITY_LEVELS,
            "open_review_findings": current_findings(db, Finding, repo.id, allowed, settings.max_findings),
            "open_or_accepted_risk_scan_findings": current_findings(db, SecurityFinding, repo.id, scan_allowed, settings.max_findings),
        })
    if "rules" in kinds:
        add_rules(evidence, db, repo)
    if "analytics" in kinds:
        evidence.add("context", "Repository analytics", repository_analytics(db, actor, repo))
    engine_stopped(stopped)
    search = search_terms(question, terms)
    if "diff" in kinds and chat.base_sha:
        add_diff(evidence, chat, repo, search, scope)
    engine_stopped(stopped)
    if "code" in kinds:
        graph_terms, passages = graph_lookup(question, terms, repo.full_name)
        add_graph(db, evidence, chat, *indexed(db, chat, actor), graph_terms, stopped, cited=cited, passages=passages)
    engine_stopped(stopped)
    capacity = evidence_capacity(settings)
    if kinds.intersection({"review_runs", "finding_observations", "run_details"}):
        add_pull_requests(evidence, db, chat, question)
    reviews = (recent_reviews(db, chat, search, question, settings.max_runs, capacity, recent_first=recent_first)
               if kinds.intersection({"review_runs", "finding_observations", "finding_activity", "run_details"}) else [])
    scans = (recent_scans(db, chat, search, settings.max_runs, capacity, recent_first=recent_first)
             if kinds.intersection({"scan_runs", "finding_observations", "finding_activity", "run_details"}) else [])
    add_runs(evidence, chat, reviews, scans, scope)
    if "run_details" in kinds:
        add_run_details(db, evidence, reviews, scans, scope)
    if kinds.intersection({"finding_observations", "finding_activity"}):
        add_observations(db, evidence, chat, reviews, scans, review_observations(db, chat, reviews, search, settings.max_findings, capacity),
                         scan_observations(db, chat, scans, search, settings.max_findings, capacity), scope, scan_scope,
                         activity="finding_activity" in kinds)
    engine_stopped(stopped)
    return evidence.items, evidence.sources
