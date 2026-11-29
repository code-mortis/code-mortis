"""Resolve user references without accepting model-generated finding identities."""

import re
from collections.abc import Mapping

from pydantic import ValidationError

from code_mortis.schemas.repository_chat import ChatAnswer, ChatChoice, ChatFindingRef, ChatQuestion

FINDING_KINDS = {"review", "scan"}
CITATIONS = re.compile(r"\bsource-[1-9][0-9]*\b", re.I)
SHA = re.compile(r"[a-f0-9]{40}")
SPANISH = re.compile(r"\b(?:hallazgos?|expl[ií]ca(?:me)?|muestra|compara|cu[aá]l|rama|revisi[oó]n|por qu[eé])\b", re.I)
PICK_ONE = re.compile(
    r"\b(?:show|find|pick|choose|give|select|muestra|mu[eé]strame|elige|dame)\b[^\n?]{0,80}"
    r"\b(?:(?:a|an|one|any|un[ao]?)\s+(?:[\w-]+\s+){0,4}(?:finding|vulnerability|hallazgo|vulnerabilidad)|"
    r"(?:one of (?:the )?|un[oa] de (?:los |las )?)(?:[\w-]+\s+){0,4}"
    r"(?:findings|vulnerabilities|hallazgos|vulnerabilidades))\b", re.I,
)
AGGREGATE = re.compile(r"\b(?:all|both|list|summary|summari[sz]e|number of|counts?|lista|todos?|resum[eé])\b", re.I)
FOLLOWUP = re.compile(
    r"\b(?:explain|fix|remediate|address|resolve|patch|compare|show|corrige|arregla|explica|compara|muestra)\b"
    r".{0,65}\b(?:(?:it|this|that|eso)(?=\s*[.!?;]|\s*$)|"
    r"(?:this|that|the|este|esta|ese|esa|el|la)\s+(?:finding|vulnerability|issue|branch|hallazgo|vulnerabilidad|rama)\b)", re.I,
)
COMPARE_WORD = re.compile(
    r"\b(?:compare|against|versus|vs|diff|difference|still|compara(?:r)?|contra|diferencia|sigue)\b", re.I,
)
CHAT = re.compile(r"\b(?:chat|conversation|conversaci[oó]n)\b", re.I)
BRANCH = re.compile(r"\b(?:branch|rama|head)\b", re.I)
CURRENT = re.compile(r"\b(?:current|latest|today|now|head|actual|reciente|[uú]ltim[oa]|hoy|ahora)\b", re.I)
REVISION = re.compile(r"\b(?:pinned|revision|commit|head|fijad[oa]|revisi[oó]n)\b", re.I)


def finding_ref(value):
    if not isinstance(value, Mapping):
        return None
    selected = {key: value.get(key) for key in ("kind", "finding_id", "record_id")}
    try:
        return ChatFindingRef.model_validate(selected).model_dump()
    except ValidationError:
        return None


def stated_source(question, history):
    """A citation ID belongs to its own answer. The newest use takes precedence."""
    ids = {identity.lower() for identity in CITATIONS.findall(question)}
    for turn in reversed(history):
        if ids.intersection(turn.get("source_ids", ())):
            matches = [source for source in turn.get("finding_sources", ()) if source["id"] in ids]
            if len(matches) == 1:
                source = matches[0]
                if source["kind"] == "code" and isinstance(turn.get("finding"), dict):
                    ref = turn["finding"]
                    scoped = turn.get("finding_scope") or {}
                    result = {**source, "kind": ref["kind"]}
                    if source.get("revision") and source["revision"] != scoped.get("revision"):
                        result["compared_revision"] = source["revision"]
                        result["recorded_revision"] = scoped.get("revision")
                        if (source["revision"] in scoped.get("revisions", ())
                                and source.get("finding_id") == ref.get("finding_id")
                                and source.get("record_id") == ref.get("record_id")):
                            result["cited_source"] = {**source, "turn_id": turn["turn_id"]}
                    return result
                return source
            return None
    return None


def stated_choice(question, history):
    choices = history[-1].get("finding_choices", ()) if history else ()
    text = question.strip().split("\n")[-1].strip().casefold().rstrip(".!?")
    for index, choice in enumerate(choices, 1):
        if text in {choice["label"].casefold().rstrip(".!?"), choice["finding_id"].casefold(),
                    str(index), f"option {index}", f"opción {index}"}:
            return finding_ref(choice)
    return None


def prior_finding(history):
    latest = history[-1] if history else {}
    if latest.get("finding"):
        return latest["finding"]
    sources = [row for row in latest.get("finding_sources", ()) if row["kind"] in FINDING_KINDS]
    if len(sources) == 1:
        return sources[0]
    return None


def loose_example(question):
    return bool(PICK_ONE.search(question) and not AGGREGATE.search(question))


def explicit_comparison(question, intent):
    # A semantic route alone cannot expand a recorded finding to a second revision.
    if intent == "chat" and CHAT.search(question) and (
        REVISION.search(question) or CURRENT.search(question) or COMPARE_WORD.search(question)
    ):
        return "chat"
    if intent == "branch" and BRANCH.search(question) and CURRENT.search(question):
        return "branch"
    return "recorded"


def choices_for(rows):
    result = []
    for row in rows:
        ref = finding_ref(row)
        if not ref or not ref["record_id"]:
            continue
        title = " ".join((row.get("label") or row.get("path") or ref["finding_id"]).split())
        label = f"{len(result) + 1}. {title}"[:100]
        revision = row.get("revision")
        detail = " · ".join(part for part in ((row.get("path") or "")[:160], (row.get("branch") or "")[:80],
                                             revision[:8] if revision else None, row.get("severity"),
                                             row.get("status"), ref["finding_id"]) if part)
        result.append({**ref, "label": label, "description": detail[:400]})
        if len(result) == 4:
            break
    return result


def clarification(question, choices=(), *, unavailable=False):
    spanish = bool(SPANISH.search(question))
    if spanish:
        message = ("No encontré el hallazgo en su ejecución guardada." if unavailable else
                   "Hay varios hallazgos posibles." if len(choices) > 1 else
                   "Encontré una coincidencia posible." if len(choices) == 1 else "Necesito identificar el hallazgo que quieres revisar.")
        prompt = ("¿Qué hallazgo quieres revisar?" if choices else
                  "¿Puedes indicar el hallazgo con su identificador, archivo o ejecución?")
    else:
        message = ("I could not read the finding in its saved run." if unavailable else
                   "Several findings could match." if len(choices) > 1 else
                   "I found a possible match." if len(choices) == 1 else "I need to identify the finding you want to review.")
        prompt = ("Which finding should I review?" if choices else
                  "Which finding should I review? You can give its ID, file, or saved run.")
    return ChatAnswer(message=message, citations=[], artifacts=[], questions=[
        ChatQuestion(prompt=prompt, options=[ChatChoice(label=choice["label"], description=choice["description"])
                                             for choice in choices])
    ]).model_dump(mode="json")


def cited_clarification(question, citation):
    current = citation.get("recorded_revision")
    previous = citation.get("compared_revision")
    if SPANISH.search(question):
        message = f"No pude recuperar el código citado en `{previous}`."
        if current:
            message += f" El hallazgo se registró en `{current}`."
        prompt = "¿Quieres usar el commit registrado, comparar la rama actual o comparar la revisión de este chat?"
    else:
        message = f"I could not retrieve the cited code at `{previous}`."
        if current:
            message += f" The finding was recorded at `{current}`."
        prompt = "Would you like the recorded commit, the current finding branch, or this chat's pinned revision?"
    return ChatAnswer(message=message, citations=[], artifacts=[],
                      questions=[ChatQuestion(prompt=prompt, options=[])]).model_dump(mode="json")


def select(candidates, *, any_finding=False, legacy=None):
    if legacy:
        # Older chat answers saved a path and a run ID before finding IDs were added to citations.
        candidates = [item for item in candidates if all(
            item.get(key) == legacy.get(key) for key in ("kind", "record_id", "path")
        )]
    if any_finding and candidates:
        return finding_ref(candidates[0]), []
    explicit = [item for item in candidates if item.get("match") == "explicit"]
    candidates = explicit or candidates
    if len(candidates) == 1 and (legacy or candidates[0].get("match") != "generic"):
        return finding_ref(candidates[0]), []
    return None, choices_for(candidates)


def scope(requested, sources):
    matches = [source for source in sources if source.kind == requested["kind"]
               and source.finding_id == requested["finding_id"]
               and (not requested["record_id"] or source.record_id == requested["record_id"])]
    if len(matches) != 1:
        raise LookupError("The finding could not be verified.")
    observation = matches[0]
    ref = finding_ref(observation.model_dump())
    if not ref or not ref["record_id"] or not SHA.fullmatch(observation.revision or ""):
        raise LookupError("The finding has no verified source revision.")
    revisions = {observation.revision}
    for source in sources:
        if source.kind in {"code", "graph"}:
            if not SHA.fullmatch(source.revision or ""):
                raise LookupError("The retrieved finding evidence has no verified source revision.")
            revisions.add(source.revision)
    return ref, {"revision": observation.revision, "revisions": sorted(revisions)}, observation
