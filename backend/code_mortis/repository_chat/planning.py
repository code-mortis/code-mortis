"""Bounded plan research and an evidence-checked Markdown artifact."""

import json
import re
import unicodedata
from collections.abc import Mapping
from itertools import zip_longest
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from code_mortis.core import file_policy
from code_mortis.reviews.verification import ResultValidationError
from code_mortis.schemas.code_graph import RepositoryPath
from code_mortis.schemas.common import StrictModel
from code_mortis.schemas.repository_chat import ChatAnswer, ChatDocument, ChatQuestion, ChatSource, Label

EXPLICIT_PLAN = re.compile(
    r"(?:^\W*(?:plan|roadmap)\b|"
    r"\b(?:write|create|draft|design|make|prepare|build|give me|need|want|revise|update|refine|"
    r"haz|hazme|crea|dame|escribe|prepara|necesito|quiero)\b.{0,35}"
    r"\b(?:plan|roadmap)\b|"
    r"\b(?:implementation plan|feature plan|planifica(?:r)?|planificaci[oó]n|hoja de ruta|diseña un plan)\b)",
    re.IGNORECASE,
)
EXISTING_PLAN = re.compile(r"(?<![\w./-])([A-Za-z0-9][A-Za-z0-9_-]{0,72}\.md)(?![\w./-])", re.IGNORECASE)
VERSIONED_PLAN = re.compile(r"-[a-f0-9]{8}\.md$", re.IGNORECASE)
EDIT_PLAN = re.compile(
    r"\b(?:revise|update|refine|extend|shorten|continue|amend|rewrite|"
    r"revisa|actualiza|ampl[ií]a|contin[uú]a)\b", re.IGNORECASE,
)
REVISIT_PLAN = re.compile(
    r"\b(?:revise|update|refine|extend|shorten|continue|amend|review|rewrite|explain|"
    r"revisa|actualiza|ampl[ií]a|contin[uú]a|explica)\b.{0,80}\bplan\b",
    re.IGNORECASE | re.DOTALL,
)
DELIVERABLE = re.compile(
    r"^\s*(?:(?:please|por favor)[ ,]+)?(?:(?:can|could|would) you (?:please )?|(?:puedes|podr[ií]as) )?"
    r"(?:create|generate|draw|plot|export|save|draft|write|make|give me|crear?|generar?|dibujar?|exportar?|guardar?|redactar?)\s+"
    r"(?:(?:me|us|a|an|the|un|una|el|la|small|short|simple|detailed|downloadable|portable|"
    r"implementation|feature|bar|pie|line|sequence|flow)\s+)*"
    r"(?P<kind>plan|roadmap|chart|gr[aá]fic[oa]|diagram(?:a)?|flowchart|mermaid(?: diagram)?|"
    r"markdown(?: (?:file|guide|document|quickstart|(?:implementation |feature )?plan))?|file|document|quickstart|archivo)\b"
    r"(?=\s*(?:$|[.,:;!?`]|\b(?:of|for|on|to|in|that|with|from|showing|about|named|containing|de|del|para|que|con)\b))", re.I,
)
PAST_ARTIFACT = re.compile(
    r"\b(?:this|that|last|previous|saved|este|ese|anterior|[uú]ltimo)\s+(?:markdown\s+)?"
    r"(file|document|chart|diagram|archivo|documento|gr[aá]fico|diagrama)\b|"
    r"\b(file|document|chart|diagram|archivo|documento|gr[aá]fico|diagrama)\s+"
    r"(?:you (?:just )?(?:created|saved|generated)|from (?:earlier|this chat)|que (?:creaste|guardaste|generaste))\b", re.I,
)

_RULES = r"(?:review\s+|custom\s+)?(?:rules|reglas)"
_RULE_VERBS = (r"propose|suggest|recommend|give me|create|generate|write|draft|make|prop[oó]n|proponer|sugiere|sugerir|"
               r"recomienda|recomendar|dame|crea|crear|genera|generar|escribe|redacta")
# Cleanup verbs also fit code ("fix the firewall rule"), so they count only for clearly saved review rules.
_EDIT_VERBS = (r"review|evaluate|consolidate|merge|clean up|dedupe|improve|fix|edit|delete|remove|apply|"
               r"revisa|eval[uú]a|consolida|fusiona|limpia|mejora|corrige|edita|elimina|borra|aplica")
_SAVED_RULES = (r"(?:custom|review|saved|existing|duplicated|duplicate|overlapping)\s+rules?|(?:the|all)\s+rules\b|"
                r"(?:my|our|these|those)\s+(?:(?:\d+|two|three|four|five|old|current|existing|custom|review|saved)\s+){0,2}rules?|rules?\s+\d+|"
                r"reglas?\s+(?:personalizadas?|de\s+revisi[oó]n|guardadas?|duplicadas?|\d+)|(?:mis|estas|esas)\s+reglas")
# Only quantity and quality words may sit between the verb and "rules": "create validation rules" is about code.
_RULE_FILLER = (r"me|us|a|an|the|some|few|couple|set|of|several|more|new|good|useful|better|additional|extra|specific|"
                r"custom|review|security|my|our|these|those|\d+|two|three|four|five|"
                r"nos|las|unas|algunas|nuevas|buenas|mejores|m[aá]s")
# "the rules engine" or "the rules file" names code, not saved rules.
_NOT_CODE = r"(?!\W+(?:engine|file|module|parser|config|class|table|schema|loader|service)s?\b)"
# A file name or a code tool near "rules" means rules in the code; the router still decides those messages.
CODE_RULES = re.compile(r"(?<![\w/])(?!(?:e\.g|i\.e)\b)[\w-]*\.[A-Za-z]\w*\b|\b(?:eslint|lint(?:er|ing)?|firewall|nginx|iptables|"
                        r"apache|validation|css|regex|routing|cors|waf|prettier|ruff|stylelint)\b", re.I)
RULES_REQUEST = re.compile(
    rf"\b(?:{_RULE_VERBS})\b(?:\W+(?:{_RULE_FILLER})){{0,4}}\W+{_RULES}\b{_NOT_CODE}|"
    rf"\b{_RULES}\b{_NOT_CODE}(?:\W+\w+){{0,4}}?\W+(?:you\s+)?(?:recommend|suggest|propose|recomiendas|sugieres|propones)\b|"
    rf"\b(?:{_EDIT_VERBS})\b(?:\W+\w+){{0,4}}?\W+(?:{_SAVED_RULES})\b{_NOT_CODE}", re.I,
)
# Saved custom rules live in the database, not in the code, so a message about rules loads them as evidence.
RULES_TOPIC = re.compile(r"\b(?:rules?|reglas?)\b", re.I)
# A follow-up in a chat whose latest artifact is a rule set refers to those rules.
RULES_FOLLOWUP = re.compile(r"\b(?:rules|reglas|artifact|artefacto|buttons?|bot[oó]n(?:es)?)\b", re.I)


def content_artifacts(item):
    # A proposed action is not saved content, so it never hides an earlier rule set.
    return [artifact for artifact in item.get("artifacts", []) if artifact.get("kind") != "action"]


def latest_rules(history):
    """The rule set of the newest history turn that saved artifacts, if that turn saved one."""
    latest = next((artifacts for item in reversed(history) if (artifacts := content_artifacts(item))), [])
    return any(artifact.get("kind") == "rules" for artifact in latest)


def requested_output(output, question, history=()):
    if output != "auto":
        return output
    # An explicit plan request wins, even when the plan is about rules.
    if not EXPLICIT_PLAN.search(question) and (
            (RULES_REQUEST.search(question) and not CODE_RULES.search(question)) or (RULES_FOLLOWUP.search(question) and latest_rules(history))):
        return "rules"
    if re.match(r"^\s*(?:please\s+)?chart\s+(?:the|our|my|current|recent)\b", question, re.I):
        return "chart"
    match = DELIVERABLE.search(question)
    if not match:
        return output
    kind = match["kind"].casefold()
    if kind.endswith("plan") or kind == "roadmap":
        return "plan"
    if kind == "chart" or kind.startswith(("gráfic", "grafic")):
        return "chart"
    if kind in {"diagram", "diagrama", "flowchart", "mermaid", "mermaid diagram"}:
        return "diagram"
    return "file"


def referenced_artifact(question, artifacts):
    """Match a prior chat artifact without treating it as repository source."""
    eligible = [a for a in artifacts if a.get("kind") in {"file", "chart", "diagram"}]
    for item in eligible:
        label = item.get("filename") or item.get("title")
        if label and label.casefold() in question.casefold():
            return item
    match = PAST_ARTIFACT.search(question)
    if not match or re.search(r"\b[\w-]+\.\w+\b", question):
        return None
    noun = (match[1] or match[2]).casefold()
    kind = ("chart" if noun in {"chart", "gráfico", "grafico"} else
            "diagram" if noun in {"diagram", "diagrama"} else "file")
    matches = [item for item in eligible if item["kind"] == kind]
    return matches[0] if len(matches) == 1 else None


Paragraph = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=450)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]
SourceID = Annotated[str, StringConstraints(pattern=r"^source-[1-9][0-9]*$")]
LookupTerms = list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]]

SOCIAL_REPLIES = (
    ({"hi", "hello", "hey", "hey there", "hello there", "hi there", "hiya", "good morning", "good evening",
      "good afternoon", "how are you", "how is it going", "hi how are you", "hello how are you"},
     "Hi! What would you like to explore?"),
    ({"hola", "buenas", "qué tal", "que tal", "hola qué tal", "hola que tal", "hola cómo estás", "hola como estas",
      "buenos días", "buenos dias", "buenas tardes", "buenas noches", "cómo estás", "como estas"},
     "¡Hola! ¿Qué te gustaría explorar?"),
    ({"thanks", "thank you", "thank you so much", "thanks a lot", "many thanks", "much appreciated"},
     "You're welcome!"),
    ({"gracias", "muchas gracias", "mil gracias", "gracias por tu ayuda"},
     "¡De nada!"),
    ({"help", "help me", "what can you do", "what can i ask", "what can you help me with", "how can you help"},
     "I can explain code and findings, trace how a feature works, and help you plan changes. "
     "I can also save charts, Mermaid diagrams, plans, files, and proposed review rules in this chat. What are you working on?"),
    ({"ayuda", "ayúdame", "ayudame", "qué puedes hacer", "que puedes hacer", "qué te puedo preguntar",
      "que te puedo preguntar", "cómo puedes ayudar", "como puedes ayudar", "en qué puedes ayudarme"},
     "Puedo explicar el código y los hallazgos, seguir el flujo de una función y ayudarte a planificar cambios. "
     "También puedo guardar gráficos, diagramas Mermaid, planes, archivos y reglas de revisión propuestas en este chat. ¿En qué estás trabajando?"),
)


class PlanObservation(StrictModel):
    summary: Note
    citations: list[SourceID] = Field(min_length=1, max_length=4)


class PlanFile(StrictModel):
    path: RepositoryPath
    change: Literal["existing", "new"]
    symbol: Note | None = Field(description="Existing symbol present in the cited code. Describe proposed symbols in the step action.")
    source_id: SourceID | None


class PlanStep(StrictModel):
    title: Label
    action: Paragraph
    files: list[PlanFile] = Field(max_length=4)


class PlanCheck(StrictModel):
    check: Note
    expected: Note


class FeaturePlan(StrictModel):
    title: Label
    goal: Paragraph
    out_of_scope: list[Note] = Field(max_length=5)
    current_behavior: list[PlanObservation] = Field(min_length=1, max_length=5)
    decisions: list[Note] = Field(min_length=1, max_length=6)
    interfaces: list[Note] = Field(max_length=6)
    steps: list[PlanStep] = Field(min_length=1, max_length=8)
    rollout: list[Note] = Field(max_length=6)
    verification: list[PlanCheck] = Field(min_length=1, max_length=8)
    acceptance: list[Note] = Field(min_length=1, max_length=6)
    assumptions: list[Note] = Field(max_length=6)


class OutputBlocker(StrictModel):
    kind: Literal["missing_repository_evidence", "unsupported_request"]
    detail: Note


class AgentReply(ChatAnswer):
    plan: FeaturePlan | None
    output_blocker: OutputBlocker | None


class Lookups(StrictModel):
    terms: LookupTerms = Field(max_length=4)


EvidenceKind = Literal["code", "review_runs", "scan_runs", "finding_counts", "finding_observations", "analytics", "context", "diff",
                       "rules", "run_details", "finding_activity"]
# Kinds that load only on request, so default turns keep their evidence budget for code and findings.
ON_REQUEST_KINDS = frozenset({"analytics", "rules", "run_details", "finding_activity"})


class Interaction(StrictModel):
    mode: Literal["conversation", "repository", "plan", "out_of_scope"]
    language: Literal["en", "es"] = "en"
    finding_intent: Literal["none", "recorded", "any", "chat", "branch"] = "none"
    finding_followup: bool = False
    message: str = Field(max_length=1800)
    questions: list[ChatQuestion] = Field(max_length=3)
    terms: LookupTerms = Field(max_length=4)
    evidence_kinds: list[EvidenceKind] = Field(default_factory=list, max_length=11)
    trace_code: bool = False
    recent_runs_first: bool = False
    # Word patterns miss many phrasings, so the router also decides whether the message is about the saved rules.
    rules_request: bool = False
    # A short name for the conversation; it replaces the truncated first question until the user renames the chat.
    title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=80)] = ""


def social_reply(output, question):
    if output != "auto":
        return None
    normalized = unicodedata.normalize("NFKC", question).casefold()
    words = " ".join(re.findall(r"[^\W_]+", normalized))
    for phrases, reply in SOCIAL_REPLIES:
        if words in phrases:
            return ChatAnswer(message=reply, citations=[], artifacts=[])
    return None


def named_plans(question):
    return EXISTING_PLAN.findall(question)


def wants_plan(output, question, history, *, saved_plan=None):
    if output == "plan":
        return True
    if output != "auto":
        return False
    if EXPLICIT_PLAN.search(question):
        return True
    if EDIT_PLAN.search(question) and (saved_plan or any(VERSIONED_PLAN.search(name) for name in named_plans(question))):
        return True
    latest = history[-1] if history else {}
    return bool(latest.get("questions") and latest.get("planning"))


def retrieval_question(question, history, saved_plan=None):
    related = []
    for turn in reversed(history):
        if not turn["planning"] or not turn["questions"]:
            break
        related.append(turn["question"][:700])
    targets = []
    if saved_plan:
        targets = re.findall(r"^   - Update (`+)([^\r\n]+?)\1", saved_plan["content"], re.MULTILINE)
    paths = [code_span(path.strip()) for _, path in targets[:4]]
    return "\n".join([question[:1800], *paths, *reversed(related)])[:3600]


def research_view(records):
    """Give the second lookup enough context to identify gaps in the first pass."""
    keys = ("kind", "path", "definitions", "imports", "status", "scope")
    view = {}
    for identity, record in records.items():
        if not isinstance(record, Mapping) or record.get("kind") not in {"code", "graph", "context"}:
            continue
        excerpt = record.get("source") or {}
        view[identity] = {key: record[key] for key in keys if key in record}
        if excerpt.get("text"):
            view[identity]["excerpt"] = excerpt["text"][:550]
    return view


def merge_evidence(first, extra, *, settings=None, interleave=False):
    from code_mortis.repository_chat.evidence import evidence_capacity
    from code_mortis.schemas.common import ChatSettings

    settings = settings or ChatSettings()
    sources = []
    records = {}
    seen = set()
    remaining = evidence_capacity(settings) - 2
    paths = set()
    # Prioritize exact code excerpts from both rounds before ancillary saved observations.
    rounds = [[(available, source) for source in refs] for available, refs in (first, extra)]
    if interleave:
        # A full first pass must leave room for the best newly discovered file.
        pairs = [item for group in zip_longest(*rounds) for item in group if item is not None]
    else:
        pairs = rounds[0] + rounds[1]
    pairs.sort(key=lambda item: -1 if item[1].kind in {"review", "scan"} and item[1].finding_id
               else {"context": 0, "code": 1, "graph": 2}.get(item[1].kind, 3))
    for available, source in pairs:
        original = available[source.id]
        value = dict(original) if isinstance(original, Mapping) else {"summary": original}
        value.pop("id", None)
        signature = json.dumps(value, ensure_ascii=False, sort_keys=True)
        if signature in seen:
            continue
        identity = f"source-{len(sources) + 1}"
        value["id"] = identity
        cost = len(json.dumps({identity: value}, ensure_ascii=False).encode()) + 2
        if (source.kind == "code" and source.path not in paths and settings.max_files
                and len(paths) >= settings.max_files):
            continue
        if cost > remaining:
            continue
        if source.kind == "code":
            paths.add(source.path)
        seen.add(signature)
        remaining -= cost
        records[identity] = value
        sources.append(source.model_copy(update={"id": identity}))
    return records, sources


def paths_in(record):
    if not isinstance(record, Mapping):
        return set()
    if record.get("kind") == "code":
        return {record.get("path")}
    if record.get("kind") == "graph":
        return {edge[name] for edge in record.get("imports", ()) for name in ("from", "to") if name in edge}
    return set()


def one_line(value):
    return " ".join(value.split())


def code_span(value):
    boundary = "`" * (1 + max((len(group) for group in re.findall(r"`+", value)), default=0))
    return f"{boundary} {value} {boundary}" if "`" in value else f"{boundary}{value}{boundary}"


def draft(plan, records, available_sources: list[ChatSource], revision, identity, policy=None):
    """Render a portable implementation plan and return its actual citations."""
    cited = {source for row in plan.current_behavior for source in row.citations}
    if not cited <= records.keys():
        raise ResultValidationError("Plan references unknown evidence.", {
            "reason": "Use source IDs from this turn for current behavior and existing files.",
            "available_ids": list(records),
        })
    known_paths = set().union(*(paths_in(record) for record in records.values()))
    for step in plan.steps:
        for file in step.files:
            # Existing paths require a matching graph or code record from this retrieval.
            if file.change == "existing":
                reference = records.get(file.source_id)
                matching = file.path in paths_in(reference)
                if not matching:
                    raise ResultValidationError("An existing file has no matching evidence.", {
                        "reason": "Cite code or graph evidence that contains the exact repository-relative path. "
                                  "If it was not retrieved, describe the module without guessing its file path.",
                        "path": file.path,
                    })
                if file.symbol and not verified_symbol(reference, file.symbol):
                    raise ResultValidationError("An existing symbol has no matching evidence.", {
                        "reason": "Use a symbol from the cited code or null. Describe proposed symbols in the step action.",
                        "path": file.path,
                    })
                cited.add(file.source_id)
            elif (file.source_id is not None or file.symbol is not None or file.path in known_paths
                  or file_policy.excluded(file.path, policy)):
                raise ResultValidationError("A proposed file is unavailable or already exists.", {
                    "reason": "Use an allowed proposed path and set its source_id to null. "
                              "For a file already in the evidence, use change=existing.",
                    "path": file.path,
                })

    def section(title, lines):
        return [f"## {title}", "", *lines, ""] if lines else []

    def bullets(title, values):
        return section(title, [f"- {one_line(value)}" for value in values])

    def refs(values):
        return " ".join(f"[{value}]" for value in dict.fromkeys(values))

    steps = []
    for position, step in enumerate(plan.steps, 1):
        steps.append(f"{position}. **{one_line(step.title)}**. {one_line(step.action)}")
        for file in step.files:
            tag = "Update" if file.change == "existing" else "Add (proposed)"
            symbol = f" in {code_span(one_line(file.symbol))}" if file.symbol else ""
            citation = f" [{file.source_id}]" if file.source_id else ""
            steps.append(f"   - {tag} {code_span(file.path)}{symbol}{citation}")

    source_lines = []
    for source in available_sources:
        if source.id in cited:
            label = code_span(source.path) if source.path else one_line(source.label)
            line = f", line {source.line}" if source.line else ""
            at = f" @ {code_span(source.revision)}" if source.revision else ""
            source_lines.append(f"- [{source.id}] {label}{line}{at}")

    content = "\n".join([
        f"# {one_line(plan.title)}", "",
        f"Repository revision {code_span(revision)}", "",
        *section("Goal", [one_line(plan.goal)]),
        *bullets("Out of scope", plan.out_of_scope),
        *section("Current implementation", [
            f"- {one_line(row.summary)} {refs(row.citations)}" for row in plan.current_behavior
        ]),
        *bullets("Decisions", plan.decisions),
        *bullets("Interfaces and contracts", plan.interfaces),
        *section("Implementation", steps),
        *bullets("Migration and rollout", plan.rollout),
        *section("Validation", [
            f"- {one_line(row.check)}. Expected result: {one_line(row.expected)}"
            for row in plan.verification
        ]),
        *bullets("Acceptance criteria", plan.acceptance),
        *bullets("Assumptions", plan.assumptions),
        *section("Evidence", source_lines),
    ])
    normalized = unicodedata.normalize("NFKD", plan.title).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")[:56].rstrip("-") or "feature"
    # Each turn produces a stable filename so old versions remain directly addressable.
    filename = f"{slug}-{identity.split('-')[0]}.md"
    return ChatDocument(kind="plan", filename=filename, content=content), cited


def verified_symbol(record, symbol):
    if any(definition.get("name") == symbol for definition in record.get("definitions", ())):
        return True
    snippet = (record.get("source") or {}).get("text", "")
    return bool(re.search(rf"(?<!\w){re.escape(symbol)}(?!\w)", snippet))
