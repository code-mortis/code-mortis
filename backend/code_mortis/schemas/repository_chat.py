"""Repository chat request, answer and artifact contracts."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from code_mortis.schemas.common import ReviewRule, StrictModel

OutputKind = Literal["auto", "chart", "diagram", "plan", "file", "rules"]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
# Git ref rules: no control characters, spaces or ref syntax, and no leading dash.
def git_ref_name(value):
    # git check-ref-format rules that the character class cannot express; dot segments would also change the API path.
    if (".." in value or "@{" in value or "//" in value or value.endswith((".lock", "/", "."))
            or any(part.startswith(".") for part in value.split("/"))):
        raise ValueError("Enter a valid branch name.")
    return value


BranchName = Annotated[str, StringConstraints(pattern=r"^[^\x00-\x20\x7f~^:?*\[\\/-][^\x00-\x20\x7f~^:?*\[\\]{0,254}$"),
                       AfterValidator(git_ref_name)]


class ChatFindingRef(StrictModel):
    kind: Literal["review", "scan"]
    finding_id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,36}$")
    record_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,36}$")


class ChatInput(StrictModel):
    request_id: UUID
    # A hard request bound that applies even when the repository removes its question limit.
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100000)]
    output: OutputKind = "auto"
    finding: ChatFindingRef | None = None
    # Omit both to use the repository's default chat connection and model.
    connection_id: str | None = Field(default=None, min_length=1, max_length=36)
    model: Annotated[str, StringConstraints(strip_whitespace=True, max_length=150)] = ""
    effort: Literal["low", "medium", "high"] = "medium"
    # A new chat can focus on one pull request or one branch; later messages keep the chat's choice.
    pull_request_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,36}$")
    branch: BranchName | None = None

    @model_validator(mode="after")
    def one_change_set(self):
        if self.pull_request_id and self.branch:
            raise ValueError("Choose a pull request or a branch, not both.")
        return self


class ChatDocument(StrictModel):
    kind: Literal["plan", "file"]
    filename: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,72}\.[A-Za-z0-9]{1,10}$")
    content: str = Field(min_length=1)


class ChartPoint(StrictModel):
    label: Label
    value: float = Field(ge=-1e15, le=1e15, allow_inf_nan=False)


class ChatChart(StrictModel):
    kind: Literal["chart"]
    title: Label
    unit: Label
    points: list[ChartPoint] = Field(min_length=1, max_length=24)


class FlowEdge(StrictModel):
    source: int = Field(ge=0, le=15)
    target: int = Field(ge=0, le=15)


class ChatDiagram(StrictModel):
    kind: Literal["diagram"]
    title: Label
    nodes: list[Label] = Field(min_length=1, max_length=16)
    edges: list[FlowEdge] = Field(max_length=32)

    @model_validator(mode="after")
    def valid_edges(self):
        if any(max(edge.source, edge.target) >= len(self.nodes) for edge in self.edges):
            raise ValueError("Diagram edges must refer to existing nodes.")
        return self


class ProposedRule(ReviewRule):
    rationale: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    citations: list[str] = Field(min_length=1, max_length=8)


class RuleSnapshot(StrictModel):
    """The saved rule a change targets, copied by the server from the turn's evidence."""
    name: str
    instructions: str
    globs: list[str]
    files: list[str]
    # Identifies the target among identical rules; answers saved before it was added have none.
    rule_id: str | None = None


class ProposedRuleChange(StrictModel):
    operation: Literal["edit", "delete"]
    target: Annotated[str, StringConstraints(pattern=r"^source-[1-9][0-9]{0,9}$")]
    rule: ReviewRule | None
    rationale: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    citations: list[str] = Field(min_length=1, max_length=8)
    saved: RuleSnapshot | None = None

    @model_validator(mode="after")
    def matching_rule(self):
        if (self.operation == "edit") != (self.rule is not None):
            raise ValueError("An edit needs the complete new rule, and a delete has no rule.")
        return self


class ChatRuleSet(StrictModel):
    kind: Literal["rules"]
    title: Label
    rules: list[ProposedRule] = Field(max_length=10)
    changes: list[ProposedRuleChange] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def not_empty(self):
        if not self.rules and not self.changes:
            raise ValueError("A rule set needs at least one new rule or change.")
        return self


class ActionTarget(StrictModel):
    """The record an action changes, copied by the server from the turn's evidence."""
    pull_request_id: str | None = None
    pull_number: int | None = None
    finding_id: str | None = None
    finding_kind: Literal["review", "scan"] | None = None
    record_id: str | None = None
    # Shown in the confirm dialog, so the person sees the record and not only model-written text.
    label: str | None = None
    path: str | None = None
    severity: str | None = None


class ChatAction(StrictModel):
    """A proposed Code Mortis action. The user confirms it, and the existing endpoint checks permission."""
    kind: Literal["action"]
    action: Literal["start_review", "set_finding_status", "start_scan"]
    title: Label
    # The evidence ID of the pull request, review run or finding; null for a scan or this chat's pull request.
    target: Annotated[str, StringConstraints(pattern=r"^source-[1-9][0-9]{0,9}$")] | None = None
    status: Literal["open", "resolved", "dismissed", "false_positive", "accepted_risk"] | None = None
    rationale: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    resolved: ActionTarget | None = None

    @model_validator(mode="after")
    def matching_fields(self):
        if (self.action == "set_finding_status") != (self.status is not None):
            raise ValueError("Only a finding status change has a status.")
        if self.action == "set_finding_status" and self.target is None or self.action == "start_scan" and self.target:
            raise ValueError("A status change targets a finding, and a scan has no target.")
        return self


class ChatChoice(StrictModel):
    label: Label
    description: str = Field(min_length=1, max_length=400)


class ChatQuestion(StrictModel):
    prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    options: list[ChatChoice] = Field(max_length=4)
    recommended_index: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def valid_options(self):
        if self.recommended_index is not None and self.recommended_index >= len(self.options):
            raise ValueError("A recommendation must refer to an available choice.")
        if len({option.label.casefold() for option in self.options}) != len(self.options):
            raise ValueError("Each choice must have a distinct label.")
        return self


class ChatAnswer(StrictModel):
    message: str = Field(min_length=1)
    citations: list[str] = Field(max_length=32)
    artifacts: list[ChatDocument | ChatChart | ChatDiagram | ChatRuleSet | ChatAction] = Field(max_length=4)
    questions: list[ChatQuestion] = Field(default_factory=list, max_length=3)
    suggestions: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]] = Field(
        default_factory=list, max_length=3)


class ChatSource(StrictModel):
    id: str
    label: str
    kind: Literal["code", "graph", "scan", "review", "context", "diff", "rule"]
    path: str | None = None
    revision: str | None = None
    record_id: str | None = None
    finding_id: str | None = None
    branch: str | None = None
    origin: Literal["graph", "github"] | None = None
    line: int | None = None
    start_byte: int | None = Field(default=None, ge=0)


class ChatRename(StrictModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class ChatSummary(StrictModel):
    id: str
    title: str
    commit_sha: str
    created_at: datetime
    pr_id: str | None = None
    pull_number: int | None = None
    branch: str | None = None
    # The file policy changed after this chat started, so only its title is shown and it can only be deleted.
    locked: bool = False


class ChatUsage(StrictModel):
    model: str | None = None
    # None means at least one provider attempt reported unknown usage.
    tokens: int | None = None


class ChatTurnOut(StrictModel):
    id: str
    question: str
    output: OutputKind = "auto"
    status: str
    finding: ChatFindingRef | None = None
    error: str | None
    answer: ChatAnswer | None
    sources: list[ChatSource]
    created_at: datetime
    finished_at: datetime | None = None
    usage: ChatUsage | None = None


class ChatRevision(StrictModel):
    pinned_sha: str
    # The revision a new chat would use now; None when GitHub cannot report it.
    latest_sha: str | None


class ChatArtifactSummary(StrictModel):
    id: str
    chat_id: str
    chat_title: str
    turn_id: str
    index: int
    kind: Literal["plan", "file", "chart", "diagram", "rules"]
    name: str
    commit_sha: str
    created_at: datetime
    pull_number: int | None = None
    branch: str | None = None


class ChatSummaryPage(StrictModel):
    items: list[ChatSummary]
    next_offset: int | None


class ChatArtifactPage(StrictModel):
    items: list[ChatArtifactSummary]
    total: int
    page: int
    page_size: int


class ChatDetail(ChatSummary):
    turns: list[ChatTurnOut]
