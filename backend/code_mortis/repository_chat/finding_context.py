"""Resolve saved findings and read their exact, authorized source file."""

import base64
import re
import time
from pathlib import PurePosixPath
from urllib.parse import quote

from sqlalchemy import Text, and_, case, cast, func, or_, select
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH

from code_mortis.code_graph import retrieval, service, store
from code_mortis.code_graph.explorer import source_redactor
from code_mortis.core import file_policy
from code_mortis.core.errors import engine_stopped
from code_mortis.core.security import safe_repo_name
from code_mortis.integrations import github
from code_mortis.models import (
    CodeGraphFile,
    Finding,
    Job,
    Occurrence,
    PullRequest,
    RepositoryChatTurn,
    ReviewRun,
    SecurityFinding,
    SecurityOccurrence,
    SecurityScan,
)
from code_mortis.repository_chat.evidence import (
    PULL_NUMBERS,
    Evidence,
    allowed_path,
    clean,
    matches,
    observation_revision,
    search_terms,
    severity,
    term_match,
)
from code_mortis.schemas.code_graph import CodeGraphLimits, blob_sha

MAX_CANDIDATES = 6
MAX_QUERY_ROWS = 24
SHA = re.compile(r"[a-f0-9]{40}")
UUIDS = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
OPEN = re.compile(r"\b(?:open|abiert[oa]s?|en estado abierto)\b", re.I)
FINDINGS = re.compile(r"\b(?:findings?|alerts?|hallazgos?|alertas?)\b", re.I)
SHOW = re.compile(r"\b(?:any|one|show|give|pick|first|an?|muestra|dame|elige|un[ao]?|cualquier[ao]?)\b", re.I)
SEVERITIES = {
    "critical": r"critical|crític[oa]s?|critic[oa]s?",
    "high": r"high|alt[oa]s?",
    "medium": r"medium|medi[oa]s?|moderad[oa]s?",
    "low": r"low|baj[oa]s?",
}
MISSING = "This saved finding is unavailable in this repository."


def oid(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("Invalid saved Git object identifier.")
    return value


def bounded(column, size):
    return case((func.octet_length(cast(column, Text)) <= size, column), else_=None)


def review_query(repository_id, pr_id=None):
    snapshot = Occurrence.snapshot
    query = (select(
        Finding.id.label("finding_id"), ReviewRun.id.label("record_id"),
        Finding.status.label("current_status"), Finding.path.label("original_path"),
        func.coalesce(snapshot["path"].as_string(), Finding.path).label("path"),
        bounded(func.coalesce(snapshot["content"].as_string(), Finding.content), 12000).label("description"),
        func.coalesce(snapshot["start_line"].as_string(), cast(Occurrence.inline_line, Text)).label("line"),
        func.coalesce(snapshot["severity"].as_string(), Finding.severity).label("severity"),
        snapshot["source_sha"].as_string().label("source_sha"), ReviewRun.head_sha, ReviewRun.status.label("run_status"),
        PullRequest.number.label("pull_number"), PullRequest.head_sha.label("current_head_sha"),
        PullRequest.head_ref, PullRequest.title.label("title"),
        func.coalesce(ReviewRun.config["head_ref"].as_string(), ReviewRun.config["head_branch"].as_string()).label("saved_branch"),
        ReviewRun.created_at,
    ).select_from(Occurrence).join(Finding, Finding.id == Occurrence.finding_id)
        .join(ReviewRun, (ReviewRun.id == Occurrence.run_id) & (Finding.pr_id == ReviewRun.pr_id))
        .join(PullRequest, PullRequest.id == ReviewRun.pr_id).where(PullRequest.repository_id == repository_id))
    # A pull request chat stays on its own pull request, even when the question names another one.
    return query.where(PullRequest.id == pr_id) if pr_id else query


def scan_query(repository_id):
    snapshot = SecurityOccurrence.snapshot
    data = snapshot["evidence"]
    path = func.coalesce(snapshot["path"].as_string(), SecurityFinding.path)
    line = data["start_line"].as_string()
    # A Mortis finding can cite supporting files before its primary file. Fetch only the line.
    primary_line = ('$[*] ? (@.revision == "current" && @.path == $path'
                    ' && @.start_line.type() == "number" && @.start_line >= 1).start_line')
    citation_line = func.jsonb_path_query_first(
        cast(data["evidence"], JSONB), cast(primary_line, JSONPATH), func.jsonb_build_object("path", path),
    )
    return (select(
        SecurityFinding.id.label("finding_id"), SecurityScan.id.label("record_id"), SecurityFinding.kind,
        SecurityFinding.state.label("current_status"), SecurityFinding.path.label("original_path"),
        path.label("path"),
        func.coalesce(snapshot["title"].as_string(), SecurityFinding.title).label("title"),
        func.coalesce(snapshot["severity"].as_string(), SecurityFinding.severity).label("severity"),
        bounded(data["remediation"].as_string(), 12000).label("remediation"),
        data["source_sha"].as_string().label("source_sha"),
        case((line.op("~")(r"^[1-9][0-9]{0,8}$"), line), else_=cast(citation_line, Text)).label("line"),
        snapshot["state"].as_string().label("recorded_state"), SecurityOccurrence.outcome,
        SecurityScan.head_sha, SecurityScan.branch, SecurityScan.status.label("run_status"), SecurityScan.created_at,
    ).select_from(SecurityOccurrence).join(SecurityFinding, SecurityFinding.id == SecurityOccurrence.finding_id)
        .join(SecurityScan, (SecurityScan.id == SecurityOccurrence.scan_id)
              & (SecurityScan.repository_id == SecurityFinding.repository_id))
        .where(SecurityFinding.repository_id == repository_id))


def metadata(kind, row, redact):
    observed = kind == "review" or row.outcome == "present"
    revision = observation_revision(row.source_sha, row.head_sha)
    if kind == "review":
        branch = row.saved_branch
        branch_origin = "saved_review" if branch else None
        if not branch and revision == row.head_sha == row.current_head_sha:
            branch, branch_origin = row.head_ref, "current_pull_request_at_saved_head"
        description = clean(redact, row.description, 1400)
        detail = {"pull_request": row.pull_number, "description": description}
        label = f"PR #{row.pull_number} · {description[:100] or row.path}"
    else:
        branch, branch_origin = row.branch, "saved_scan"
        secret = row.kind == "secret"
        label = "Exposed credential finding" if secret else row.title
        detail = {"finding_kind": row.kind, "recorded_state": row.recorded_state,
                  "remediation": "Revoke or rotate the exposed credential and remove it from the repository."
                  if secret else clean(redact, row.remediation, 1000)}
    line = int(row.line) if isinstance(row.line, str) and re.fullmatch(r"[1-9][0-9]{0,8}", row.line) else None
    return {"kind": kind, "finding_id": row.finding_id, "record_id": row.record_id, "label": clean(redact, label, 250),
            "path": row.path, "revision": revision, "run_revision": row.head_sha,
            "revision_origin": "observation" if row.source_sha is not None else "saved_run_head",
            "source_matches_run_head": bool(revision and revision == row.head_sha),
            "branch": clean(redact, branch, 240) or None, "branch_origin": branch_origin,
            "status": row.current_status, "severity": severity({"severity": row.severity}),
            "run_status": row.run_status, "observation_outcome": "observed" if kind == "review" else row.outcome,
            "observed": observed, "line": line, **detail}


def in_scope(repo, row, redact, *, kind):
    rules = (store.policy(repo), file_policy.policy(repo.scan_settings))
    return all(allowed_path(path, rules, dependency=kind == "scan" and row.kind == "dependency")
               and redact(path) == path for path in (row.path, row.original_path))


def previous_refs(prior_sources):
    values = []
    for source in prior_sources[:12]:
        row = source if isinstance(source, dict) else source.model_dump()
        if row.get("kind") in {"review", "scan"} and (row.get("finding_id") or row.get("record_id") and row.get("path")):
            values.append((row["kind"], row.get("finding_id"), row.get("record_id"), row.get("path")))
    return values


def candidates(db, chat, actor, terms, question, prior_sources=(), *, any_finding=False, max_findings=None):
    repo, actor, _ = service.local_access(db, chat.repository_id, actor.id, enabled=False, initiator=False)
    redact = source_redactor(db, actor, repo)
    prior = previous_refs(prior_sources)
    exact = set(UUIDS.findall(question.casefold()))
    useful = search_terms(question, terms)
    identities = exact | {term for term in search_terms(question) if len(term) <= 36}
    numbers = {int(number) for number in PULL_NUMBERS.findall(question)}
    mentions_findings = bool(FINDINGS.search(question))
    open_only = mentions_findings and bool(OPEN.search(question))
    severities = {level for level, pattern in SEVERITIES.items() if re.search(rf"\b(?:{pattern})\b", question, re.I)}
    generic_request = any_finding or (mentions_findings and bool(open_only or severities or SHOW.search(question)))
    results = []
    for kind, query in (("review", review_query(repo.id, chat.pr_id)), ("scan", scan_query(repo.id))):
        rows = query.subquery()
        kind_prior = [(finding, record, path) for source_kind, finding, record, path in prior if source_kind == kind]
        previous = [and_(rows.c.finding_id == finding, rows.c.record_id == record) if finding and record
                    else rows.c.finding_id == finding if finding else and_(rows.c.record_id == record, rows.c.path == path)
                    for finding, record, path in kind_prior]
        prior_match = or_(*previous) if previous else False
        explicit = or_(rows.c.finding_id.in_(identities), rows.c.record_id.in_(identities))
        numbered = rows.c.pull_number.in_(numbers) if kind == "review" else False
        columns = (rows.c.title, rows.c.path, rows.c.description) if kind == "review" else (rows.c.title, rows.c.path, rows.c.branch)
        search = term_match(useful, *columns) if useful else False
        generic = (rows.c.current_status == "open") if generic_request else False
        ranked = select(rows).where(or_(explicit, numbered, prior_match, search, generic)).order_by(
            case((explicit, 0), (numbered, 1), (prior_match, 2), (search, 3), else_=4),
            rows.c.created_at.desc(), rows.c.finding_id, rows.c.record_id)
        exact_record = rows.c.record_id.in_(exact)
        exact_finding = rows.c.finding_id.in_(exact)
        if kind == "scan":
            ranked = ranked.where(or_(rows.c.outcome == "present", exact_record, prior_match) if not open_only
                                  else or_(rows.c.outcome == "present", exact_record))
        if open_only or generic_request:
            ranked = ranked.where(or_(rows.c.current_status == "open", exact_record, exact_finding))
        if severities:
            ranked = ranked.where(or_(rows.c.severity.in_(severities), exact_record, exact_finding))
        for row in db.execute(ranked.limit(min(MAX_QUERY_ROWS, max_findings) if max_findings else MAX_QUERY_ROWS)):
            if not in_scope(repo, row, redact, kind=kind):
                continue
            item = metadata(kind, row, redact)
            lexical = (matches(item["label"], useful) + 2 * matches(item["path"], useful)
                       + matches(row.title, useful) + matches(item["branch"] or "", useful))
            if row.finding_id in identities or row.record_id in identities:
                match, strength = "explicit", 100
            elif kind == "review" and row.pull_number in numbers:
                match, strength = "pull_request", 60
            elif any((finding == row.finding_id if finding else path == row.path)
                     and (record is None or record == row.record_id) for finding, record, path in kind_prior):
                match, strength = "prior", 50
            elif lexical:
                match, strength = "search", 10
            else:
                match, strength = "generic", 0
            if match == "generic" and not generic_request:
                continue
            item["match"] = match
            rank = (-strength, not item["observed"], -lexical, -row.created_at.timestamp())
            results.append((rank, item))
    ordered, seen = [], set()
    for _, item in sorted(results, key=lambda result: result[0]):
        key = item["kind"], item["finding_id"]
        if key not in seen:
            seen.add(key)
            ordered.append({field: item[field] for field in ("kind", "finding_id", "record_id", "label", "path",
                            "revision", "branch", "status", "severity", "observation_outcome", "match")})
        if len(ordered) == MAX_CANDIDATES:
            break
    return ordered


def find_row(db, repository_id, ref, pr_id=None):
    kind, finding_id, record_id = ref.get("kind"), ref.get("finding_id"), ref.get("record_id")
    if kind not in {"review", "scan"} or not valid_id(finding_id) or (record_id is not None and not valid_id(record_id)):
        raise LookupError(MISSING)
    query = (review_query(repository_id, pr_id) if kind == "review" else scan_query(repository_id)).subquery()
    selected = select(query).where(query.c.finding_id == finding_id)
    if record_id is not None:
        selected = selected.where(query.c.record_id == record_id)
    elif kind == "scan":
        selected = selected.where(query.c.outcome == "present")
    row = db.execute(selected.order_by(query.c.created_at.desc(), query.c.record_id).limit(1)).first()
    if not row:
        raise LookupError(MISSING)
    return kind, row


def valid_id(value):
    return isinstance(value, str) and 1 <= len(value) <= 36 and bool(re.fullmatch(r"[A-Za-z0-9_-]+", value))


def resolve(db, chat, actor, ref):
    repo, actor, _ = service.local_access(db, chat.repository_id, actor.id, enabled=False, initiator=False)
    redact = source_redactor(db, actor, repo)
    kind, row = find_row(db, repo.id, ref, chat.pr_id)
    if not in_scope(repo, row, redact, kind=kind):
        raise LookupError(MISSING)
    return repo, actor, row, redact, metadata(kind, row, redact)


def check(db, chat, actor, ref, revision):
    _, _, _, _, item = resolve(db, chat, actor, ref)
    if item["revision"] != revision:
        raise LookupError(MISSING)


def graph_blob(db, chat, actor, revision, path, limit, stopped):
    if not chat.graph_enabled:
        return None
    query = retrieval.GraphQuery(repository_id=chat.repository_id, commit_sha=revision, operation="status")
    try:
        row = retrieval.snapshot(db, query, actor.id)
        if not row or row.status not in service.USABLE or store.excluded(path, row.policy):
            return None
        file = db.get(CodeGraphFile, (row.id, path))
        if not file or file.status not in {"parsed", "partial", "unsupported"} or file.size_bytes > limit:
            return None
        with store.locked(shared=True):
            root = store.directory(chat.repository_id)
            if store.git(root, "rev-parse", store.reference(row.id), stopped=stopped).strip().decode() != revision:
                return None
            entry = store.tree(root, revision, stopped=stopped).get(path)
            if (not entry or entry[:2] not in {("100644", "blob"), ("100755", "blob")}
                    or entry[2:] != (file.blob_sha, file.size_bytes)):
                return None
            return store.read_blob(root, file.blob_sha, file.size_bytes, stopped=stopped, max_bytes=limit)
    except (service.AccessLost, TimeoutError):
        raise
    except (ValueError, OSError):
        return None


class GitHubSource:
    def __init__(self, db, repo, stopped, *, pulls=False):
        self.db = db
        self.repo = repo
        self.name = safe_repo_name(repo.full_name)
        self.stopped = stopped
        self.pulls = pulls
        self.token = None
        self.until = None
        self.remaining = 5 * 1024 * 1024

    def read(self, endpoint, size):
        engine_stopped(self.stopped)
        if self.until is None:
            self.until = time.monotonic() + 20
        if time.monotonic() >= self.until or size > self.remaining:
            raise ValueError("The GitHub source read reached its limit.")
        if not self.token:
            self.token = github.repository_read_token(self.db, self.repo.installation_id, self.repo.id, pulls=self.pulls)
        result = github.request("GET", f"/repos/{self.name}/{endpoint}", self.token, max_response_bytes=size)
        engine_stopped(self.stopped)
        if time.monotonic() >= self.until or not isinstance(result, dict):
            raise ValueError("GitHub did not return a valid pinned source.")
        # Each bounded request consumes its maximum allocation up to the total request limit.
        self.remaining -= size
        return result

    def file_entry(self, revision, path):
        commit = self.read(f"git/commits/{oid(revision)}", 128 * 1024)
        if commit.get("sha") != revision or not isinstance(commit.get("tree"), dict):
            raise ValueError("GitHub did not return the pinned commit.")
        parts = PurePosixPath(path).parts
        if len(parts) > 12:
            raise ValueError("The finding file is below the allowed tree depth.")
        tree_sha = oid(commit["tree"].get("sha"))
        for index, name in enumerate(parts):
            result = self.read(f"git/trees/{tree_sha}", 320 * 1024)
            listed = result.get("tree")
            if result.get("sha") != tree_sha or result.get("truncated") is not False or not isinstance(listed, list):
                raise ValueError("GitHub did not return the complete pinned tree.")
            entries = [entry for entry in listed if isinstance(entry, dict) and entry.get("path") == name]
            if len(entries) != 1:
                raise ValueError("The exact path was not found in the pinned tree.")
            entry = entries[0]
            if index == len(parts) - 1:
                return entry
            if entry.get("mode") != "040000" or entry.get("type") != "tree":
                raise ValueError("A directory in the source path is not a regular tree.")
            tree_sha = oid(entry.get("sha"))
        raise ValueError("The source file path is empty.")

    def blob(self, revision, path, limit):
        entry = self.file_entry(revision, path)
        size = entry.get("size")
        if (entry.get("mode") not in {"100644", "100755"} or entry.get("type") != "blob"
                or type(size) is not int or not 0 <= size <= limit):
            raise ValueError("The source is not an eligible regular file.")
        expected = oid(entry.get("sha"))
        encoded_size = (size + 2) // 3 * 4
        # Include JSON-escaped line breaks in the base64 response.
        result = self.read(f"git/blobs/{expected}", encoded_size + ((encoded_size + 59) // 60) * 2 + 4096)
        content = result.get("content")
        if (result.get("sha") != expected or type(result.get("size")) is not int or result["size"] != size
                or result.get("encoding") != "base64" or not isinstance(content, str)):
            raise ValueError("GitHub did not return the pinned source blob.")
        raw = base64.b64decode(content.replace("\n", ""), validate=True)
        if len(raw) != size or blob_sha(raw) != expected:
            raise ValueError("The source blob does not match the recorded Git object.")
        return raw

    def branch_head(self, kind, row, branch):
        if kind == "scan":
            if not branch or branch != row.branch:
                raise ValueError("The saved scan branch is unavailable.")
        else:
            result = self.read(f"pulls/{row.pull_number}", 256 * 1024)
            head, base = result.get("head"), result.get("base")
            if result.get("number") != row.pull_number or not same_repository(head, self.repo.id) or not same_repository(base, self.repo.id):
                raise ValueError("The current pull request head is outside this repository.")
            branch = head.get("ref")
            if (not isinstance(branch, str) or not 1 <= len(branch) <= 240
                    or (row.saved_branch and row.saved_branch != branch)):
                raise ValueError("GitHub did not return the expected pull request branch.")
        result = self.read(f"git/ref/heads/{quote(branch, safe='')}", 32 * 1024)
        target = result.get("object")
        if result.get("ref") != f"refs/heads/{branch}" or not isinstance(target, dict) or target.get("type") != "commit":
            raise ValueError("GitHub did not return the requested branch.")
        return branch, oid(target.get("sha"))


def same_repository(side, identity):
    return (isinstance(side, dict) and isinstance(side.get("repo"), dict)
            and type(side["repo"].get("id")) is int and side["repo"]["id"] == identity)


def excerpt(raw, line, redact, *, approximate=False):
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "unavailable", None
    if "\0" in text or "\ufffd" in text:
        return "unavailable", None
    if redact(text) != text.replace("\r\n", "\n"):
        return "redacted", None
    lines = raw.splitlines(keepends=True)
    if not lines or (line and line > len(lines) and not approximate):
        return "line_unavailable", None
    anchor = min((line or 1) - 1, len(lines) - 1)
    start = max(0, anchor - 10)
    if sum(map(len, lines[start:anchor])) > 1200:
        start = anchor
    text = b"".join(lines[start:anchor + 26])[:3600].decode("utf-8", errors="ignore")
    return "available", {"text": text, "start_line": start + 1,
                         "end_line": start + 1 + text.count("\n") - text.endswith("\n"),
                         "start_byte": sum(map(len, lines[:start]))}


def source(db, chat, actor, remote, rules, item, revision, redact, stopped, *, limit, line=None, approximate=False):
    engine_stopped(stopped)
    if not revision:
        return "unavailable", None, None, 0
    if item.get("finding_kind") == "secret":
        return "redacted", None, None, 0
    if not allowed_path(item["path"], rules):
        return "excluded", None, None, 0
    if limit <= 0:
        return "limit_reached", None, None, 0
    raw = graph_blob(db, chat, actor, revision, item["path"], limit, stopped)
    if raw is not None:
        status, text = excerpt(raw, line, redact, approximate=approximate)
        return status, text, "graph", len(raw)
    try:
        raw = remote.blob(revision, item["path"], limit)
    except TimeoutError:
        raise
    except (github.GitHubError, ValueError, OSError):
        return "unavailable", None, None, 0
    status, text = excerpt(raw, line, redact, approximate=approximate)
    return status, text, "github", len(raw)


def cited_comparison(db, chat, item, cited_source):
    previous = db.execute(select(RepositoryChatTurn.sources, Job.payload).join(Job, Job.id == RepositoryChatTurn.job_id)
        .where(RepositoryChatTurn.chat_id == chat.id, Job.id == cited_source.get("turn_id"),
               Job.kind == "repository_chat", Job.status == "done")).first()
    ref = {key: item[key] for key in ("kind", "finding_id", "record_id")}
    if previous is None or previous.payload.get("resolved_finding") != ref:
        raise LookupError(MISSING)
    scope = previous.payload.get("finding_scope") or {}
    if scope.get("revision") != item["revision"]:
        raise LookupError(MISSING)
    for source in previous.sources:
        if (source.get("kind") == "code" and source.get("id") == cited_source.get("id")
                and source.get("revision") == cited_source.get("revision") and source.get("revision") in scope.get("revisions", ())
                and all(source.get(key) == item[key] for key in ("path", "record_id", "finding_id"))):
            return {"role": "previously_cited_revision", "revision": oid(source["revision"]),
                    "branch": source.get("branch"), "source_status": "unavailable"}
    raise LookupError(MISSING)


def load(db, chat, actor, ref, *, stopped=lambda: False, compare_branch=False, compare_chat=False, cited_source=None, settings=None):
    repo, actor, row, redact, item = resolve(db, chat, actor, ref)
    evidence = Evidence(redact, settings)
    kind, path, revision = item["kind"], item["path"], item["revision"]
    reference = {"finding_id": item["finding_id"], "record_id": item["record_id"], "path": path}
    branch = item["branch"]
    remote = GitHubSource(db, repo, stopped, pulls=compare_branch and kind == "review")
    rules = (store.policy(repo), file_policy.policy(repo.scan_settings))
    limits = CodeGraphLimits.model_validate(rules[0]["limits"])
    max_file = min(limits.max_file_bytes, evidence.settings.max_file_bytes or limits.max_file_bytes)
    comparison = cited_comparison(db, chat, item, cited_source) if cited_source else None
    status, text, origin, used = "not_observed", None, None, 0
    if item["observed"]:
        status, text, origin, used = source(db, chat, actor, remote, rules, item, revision, redact, stopped,
                                          limit=max_file, line=item["line"])
    if comparison is None and compare_chat:
        comparison = {"role": "chat_revision", "revision": oid(chat.commit_sha), "source_status": "unavailable"}
    elif comparison is None and compare_branch:
        comparison = {"role": "current_finding_branch", "source_status": "unavailable"}
        if item["observed"]:
            try:
                name, head = remote.branch_head(kind, row, branch)
                if redact(name) == name:
                    comparison.update(branch=name, revision=head,
                        branch_origin="saved_scan_branch" if kind == "scan" else "current_pull_request_head")
            except TimeoutError:
                raise
            except (github.GitHubError, ValueError, OSError):
                pass
    head_text = head_origin = None
    if comparison and item["observed"] and comparison.get("revision"):
        same_revision = comparison["revision"] == revision
        if same_revision:
            head_status, head_text, head_origin = status, text, origin
        else:
            head_status, head_text, head_origin, _ = source(db, chat, actor, remote, rules, item, comparison["revision"],
                redact, stopped, limit=min(max_file, limits.max_source_bytes - used),
                line=item["line"], approximate=True)
        comparison.update(source_status=head_status, approximate_line=bool(not same_revision and item["line"]))
    detail = {key: value for key, value in item.items() if key not in {"kind", "label", "line", "revision", "branch", *reference}}
    evidence.add(kind, item["label"], {**detail, "role": "observed_finding" if item["observed"] else "finding_outcome",
        "source_status": status, "comparison": comparison, "source_scope": "the recorded finding and its exact saved file"},
        **reference, revision=revision, branch=branch, line=item["line"])
    if text:
        evidence.add("code", path, {"role": "finding_revision", "source": text},
                     **reference, revision=revision, branch=branch if item["source_matches_run_head"] else None,
                     origin=origin, line=item["line"] or text["start_line"],
                     start_byte=text["start_byte"])
    if head_text:
        evidence.add("code", path, {"role": comparison["role"], "source": head_text,
                                  "approximate_line": comparison["approximate_line"],
                                  "scope": "code at the compared revision; saved line positions may have moved"},
                     **reference, revision=comparison["revision"], branch=comparison.get("branch"), origin=head_origin,
                     line=head_text["start_line"], start_byte=head_text["start_byte"])
    engine_stopped(stopped)
    return evidence.items, evidence.sources
