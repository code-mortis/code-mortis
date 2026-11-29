import type { Schema } from "../api";

export type ChatFindingRef = NonNullable<Schema["ChatInput"]["finding"]>;

export type FindingChatMetadata = {
  repositoryId: number;
  finding: ChatFindingRef;
  path?: string;
  revision?: string;
  branch?: string;
};

const recordPattern = /^[A-Za-z0-9_-]{1,36}$/;
const commitPattern = /^[a-f0-9]{40}$/;
const repositoryPart = /^[A-Za-z0-9._-]{1,100}$/;

export function findingChatPath(repositoryId: number, finding: ChatFindingRef) {
  const params = new URLSearchParams({ finding_type: finding.kind, finding_id: finding.finding_id });
  if (finding.record_id) params.set("record_id", finding.record_id);
  return "/repositories/" + repositoryId + "/chat?" + params;
}

export function findingFromQuery(params: URLSearchParams): ChatFindingRef | null {
  const kind = params.get("finding_type");
  const findingId = params.get("finding_id");
  const recordId = params.get("record_id");
  if ((kind !== "review" && kind !== "scan") || !findingId || !recordPattern.test(findingId)
      || (recordId !== null && !recordPattern.test(recordId))) return null;
  return { kind, finding_id: findingId, ...(recordId ? { record_id: recordId } : {}) };
}

export function findingKey(finding?: ChatFindingRef | null) {
  return finding ? [finding.kind, finding.finding_id, finding.record_id ?? ""].join(":") : "";
}

export function matchFindingMetadata(state: unknown, repositoryId: string, finding?: ChatFindingRef | null) {
  const metadata = (state as { findingChat?: FindingChatMetadata } | null)?.findingChat;
  if (!finding || !metadata || String(metadata.repositoryId) !== repositoryId
      || findingKey(metadata.finding) !== findingKey(finding)) return undefined;
  return {
    path: typeof metadata.path === "string" ? metadata.path : undefined,
    revision: typeof metadata.revision === "string" && commitPattern.test(metadata.revision) ? metadata.revision : undefined,
    branch: typeof metadata.branch === "string" ? metadata.branch : undefined,
  };
}

export function githubFindingBlob(repository: string | undefined, revision: string, path: string, line?: number | null) {
  const segments = repository?.split("/");
  const file = path.split("/");
  if (!segments || segments.length !== 2 || !segments.every((segment) => repositoryPart.test(segment) && segment !== "." && segment !== "..")
      || !commitPattern.test(revision) || file.some((part) => !part || part === "." || part === ".." || /[\\\x00-\x1f\x7f]/.test(part))) return null;
  try {
    const path = file.map(encodeURIComponent).join("/");
    const anchor = typeof line === "number" && Number.isSafeInteger(line) && line > 0 ? "#L" + line : "";
    return "https://github.com/" + segments.map(encodeURIComponent).join("/") + "/blob/" + revision + "/" + path + anchor;
  } catch {
    return null;
  }
}
