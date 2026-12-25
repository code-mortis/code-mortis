import { readFile } from "node:fs/promises";
import { createServer, type ServerResponse } from "node:http";
import { expect, test, type Locator, type Page } from "@playwright/test";
import type { Schema } from "../src/api";

const repository = "/repositories/22";
const chatPage = repository + "/chat";
const chatsApi = repository + "/chats";
const revision = "a".repeat(40);
const currentRevision = "b".repeat(40);
const sourcePath = "src/review/queue.ts";
const sourceStart = 1200;
const prompt = "Explain the review flow and save the results.";
const answerText = "The queue hands each review to a worker.";
const planText = "## Retry plan\n\nAdd a retry test.\n\n[External note](https://example.test/note)";
const turnId = "6f70c388-7bf8-4423-b4cd-18d601244603";
const savedId = "cf37b765-a466-488d-8658-634adff0834b";
const otherId = "1f758141-0f28-4f6b-9c54-54a3b9727f96";
const createdAt = "2026-11-28T12:00:00Z";
const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/;

const answer: Schema["ChatAnswer"] = {
  message: answerText + " [source-1] [source-4]\n\nThe saved review and scan include earlier observations. [source-2] [source-3]",
  citations: ["source-1", "source-2", "source-3", "source-4"],
  questions: [],
  artifacts: [
    { kind: "diagram", title: "Review flow", nodes: ["Queue", "Worker"], edges: [{ source: 0, target: 1 }] },
    { kind: "chart", title: "Recent reviews", unit: "Runs", points: [{ label: "Complete", value: 8 }, { label: "Partial", value: 2 }] },
    { kind: "plan", filename: "retry-plan.md", content: planText },
    { kind: "file", filename: "review-notes.txt", content: "Queue ownership belongs to the worker." },
  ],
};
const sources: Schema["ChatSource"][] = [
  { id: "source-1", label: sourcePath + ":42", kind: "code", path: sourcePath, revision, line: 42, start_byte: sourceStart },
  { id: "source-2", label: "Review run for pull request #3", kind: "review", revision, record_id: savedId },
  { id: "source-3", label: "Security scan of main", kind: "scan", revision, record_id: otherId },
  { id: "source-4", label: "Indexed graph summary", kind: "graph", revision },
];

function summary(id: string, title: string): Schema["ChatSummary"] {
  return { id, title, commit_sha: revision, created_at: createdAt, locked: false };
}

function turn(question: string, status = "queued", output: Schema["ChatTurnOut"]["output"] = "auto"): Schema["ChatTurnOut"] {
  return { id: turnId, question, output, status, error: null, answer: status === "done" ? answer : null,
    sources: status === "done" ? sources : [], created_at: createdAt,
    ...(status === "done" ? { finished_at: "2026-11-28T12:00:12Z", usage: { model: "test-model", tokens: 1234 } } : {}) };
}

type Submission = Schema["ChatInput"] & { chatId: string };

async function mockRepository(page: Page, chatSettings?: Partial<Schema["ChatSettings"]>, repositoryFields: Partial<Schema["RepositoryOut"]> = {}) {
  const saved = new Map<string, Schema["ChatDetail"]>();
  const requests = new Map<string, Schema["ChatTurnOut"]>();
  const state = {
    saved, submissions: [] as Submission[], detailReads: [] as string[], cancelCalls: 0,
    denied: false, loseNextSend: false, latest: null as string | null, pullSearches: [] as string[],
    fileSearches: [] as string[],
  };
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.slice("/api/v1".length);
    if (path.endsWith("/events") && url.origin !== new URL(page.url()).origin) return route.continue();
    if (path === "/setup/status") return route.fulfill({ json: { configured: true, public_url: url.origin } });
    if (path === "/auth/me") {
      return route.fulfill({ json: { id: 7, login: "developer", role: "member", csrf: "csrf", avatar_url: "" } });
    }
    if (path === "/repositories") {
      return route.fulfill({ json: [{ id: 22, installation_id: 10, full_name: "acme/project", private: true,
        active: true, enabled: true, code_graph_enabled: true, connection_id: "connection", settings: {},
        ...(chatSettings ? { chat_settings: chatSettings } : {}), ...repositoryFields }] });
    }
    if (path === repository + "/code-graph/view") {
      const commit = url.searchParams.get("commit_sha") ?? currentRevision;
      return route.fulfill({ json: { status: "ready", commit_sha: commit, observed_sha: currentRevision,
        branch: commit === currentRevision ? "main" : null,
        snapshot_id: "snapshot-" + commit, mode: "files", nodes: [], edges: [], total_files: 0, total_links: 0,
        max_connections: 0, truncated: false } });
    }
    if (path === repository + "/code-graph/files") {
      state.fileSearches.push(url.searchParams.get("commit_sha") + ":" + url.searchParams.get("query"));
      const files = ["backend/app/main.py", "docs/manual.md"].filter((file) => file.includes(url.searchParams.get("query")!))
        .map((file) => ({ id: file, kind: "file" as const, path: file, language: null, incoming: 0, outgoing: 0, file_count: 1 }));
      return route.fulfill({ json: { files, truncated: false } satisfies Schema["RepositoryGraphFiles"] });
    }
    if (path === repository + "/code-graph/source") {
      const start = Number(url.searchParams.get("start_byte"));
      if (url.searchParams.get("commit_sha") !== revision || url.searchParams.get("path") !== sourcePath) {
        return route.fulfill({ status: 404, json: { detail: "This file is not in the selected index." } });
      }
      const line = start === sourceStart ? 42 : 1;
      const text = start === sourceStart ? "const review = new ReviewQueue();" : "import { ReviewQueue } from './worker';";
      return route.fulfill({ json: {
        repository_id: 22, commit_sha: revision, snapshot_id: "snapshot-" + revision, status: "ready",
        extractor_version: "test", policy_digest: null, capabilities: {}, definition_languages: [], gaps: [],
        truncated: false, source_state: "available", next_cursor: null,
        items: [{ kind: "source", path: sourcePath, blob_sha: revision, text, start_byte: start,
          end_byte: start + text.length, start_line: line, end_line: line }],
      } satisfies Schema["GraphRead"] });
    }
    if (path === chatsApi) {
      const offset = Number(url.searchParams.get("offset") ?? "0");
      const query = url.searchParams.get("query")?.toLowerCase();
      const rows = [...saved.values()].filter(({ title }) => !query || title.toLowerCase().includes(query));
      return route.fulfill({ json: rows.slice(offset, offset + 25).map(({ id, title, pull_number, branch, locked }) => ({ ...summary(id, title), pull_number, branch, locked })) });
    }
    if (path === "/pulls/pr-12") {
      return route.fulfill({ json: { pull_request: { id: "pr-12", number: 12, title: "Retry failed reviews" } } });
    }
    if (path === repository + "/chat-search") {
      const query = url.searchParams.get("query")!.toLowerCase();
      const items = [...saved.values()].filter(({ title }) => title.toLowerCase().includes(query))
        .map(({ id, title, pull_number, branch, locked }) => ({ ...summary(id, title), pull_number, branch, locked }));
      return route.fulfill({ json: { items, next_offset: null } satisfies Schema["ChatSummaryPage"] });
    }
    if (path === "/pulls") {
      state.pullSearches.push(url.searchParams.get("q") ?? "");
      return route.fulfill({ json: { groups: [{ group: "open", total: 1, page: 1, has_more: false,
        items: [{ id: "pr-12", number: 12, title: "Retry failed reviews" }] }] } });
    }
    if (path === repository + "/chat-branches") return route.fulfill({ json: ["fix/retries"] });
    if (path === repository + "/chat-artifacts") {
      const kind = url.searchParams.get("kind");
      const items = [...saved.values()].flatMap((chat) => chat.turns.flatMap((turn) => (turn.answer?.artifacts ?? [])
        .flatMap((artifact, index) => artifact.kind === "action" ? [] : [{ id: turn.id + "-" + index, chat_id: chat.id, chat_title: chat.title, turn_id: turn.id, index, kind: artifact.kind,
          name: "filename" in artifact ? artifact.filename : artifact.title, commit_sha: chat.commit_sha, created_at: createdAt }])))
        .filter((item) => !kind || item.kind === kind);
      const page = Number(url.searchParams.get("page") ?? "1");
      return route.fulfill({ json: { items: items.slice((page - 1) * 25, page * 25), total: items.length, page, page_size: 25 } satisfies Schema["ChatArtifactPage"] });
    }
    if (!path.startsWith(chatsApi + "/")) return route.fulfill({ json: [] });

    const [chatId, action, target, command] = path.slice(chatsApi.length + 1).split("/");
    if (state.denied) return route.fulfill({ status: 403, json: { detail: "Repository access is no longer available." } });
    if (!action && request.method() === "PATCH") {
      const chat = saved.get(chatId)!;
      chat.title = (request.postDataJSON() as Schema["ChatRename"]).title;
      return route.fulfill({ json: summary(chatId, chat.title) });
    }
    if (action === "revision") {
      const chat = saved.get(chatId)!;
      return route.fulfill({ json: { pinned_sha: chat.commit_sha, latest_sha: state.latest ?? chat.commit_sha } });
    }
    if (!action && request.method() === "DELETE") {
      saved.delete(chatId);
      return route.fulfill({ status: 204, body: "" });
    }
    if (!action) {
      state.detailReads.push(chatId);
      const chat = saved.get(chatId);
      return chat && !chat.locked ? route.fulfill({ json: chat }) : route.fulfill({ status: 404, json: { detail: "Chat unavailable." } });
    }
    if (request.method() === "POST" && action === "turns" && !target) {
      const body = request.postDataJSON() as Schema["ChatInput"];
      state.submissions.push({ chatId, ...body });
      const key = chatId + "/" + body.request_id;
      let submitted = requests.get(key);
      if (!submitted) {
        const chat = saved.get(chatId) ?? { ...summary(chatId, body.question), turns: [],
          ...(body.pull_request_id ? { pr_id: body.pull_request_id, pull_number: 12 } : {}), ...(body.branch ? { branch: body.branch } : {}) };
        submitted = { ...turn(body.question, "queued", body.output), finding: body.finding ?? null,
          id: chat.turns.length ? crypto.randomUUID() : turnId };
        chat.turns.push(submitted);
        saved.set(chatId, chat);
        requests.set(key, submitted);
      }
      if (state.loseNextSend) {
        state.loseNextSend = false;
        return route.abort("failed");
      }
      return route.fulfill({ status: 202, json: submitted });
    }
    if (request.method() === "POST" && action === "turns" && command === "cancel") {
      const submitted = saved.get(chatId)?.turns.find((item) => item.id === target);
      if (submitted) {
        state.cancelCalls++;
        submitted.status = "cancelled";
        return route.fulfill({ json: submitted });
      }
    }
    return route.fulfill({ status: 404, json: { detail: "Chat message unavailable." } });
  });
  return state;
}

async function download(page: Page, button: Locator) {
  const [file] = await Promise.all([page.waitForEvent("download"), button.click()]);
  const path = await file.path();
  expect(path).not.toBeNull();
  return { name: file.suggestedFilename(), text: await readFile(path!, "utf8") };
}

const composer = (page: Page) => page.getByRole("textbox", { name: "Message", exact: true });
const send = (page: Page) => page.getByRole("button", { name: "Send", exact: true });
const cancel = (page: Page) => page.getByRole("button", { name: "Cancel answer" });
const messages = (page: Page) => page.getByRole("region", { name: "Chat messages", exact: true });

test("open repository chat from Code graph and reopen its saved answer and files", async ({ page }, info) => {
  const server = await mockRepository(page);
  await page.goto(repository + "/code-graph");
  const mobile = info.project.name === "mobile";
  if (mobile) await page.getByRole("button", { name: "Open navigation" }).click();
  const navigation = page.getByRole("navigation", { name: "Repository sections" });
  const chatLink = navigation.getByRole("link", { name: "Repository chat", exact: true });
  await expect(chatLink).toBeVisible();
  const navLabels = await navigation.getByRole("link").allTextContents();
  expect(navLabels[navLabels.indexOf("Code graph") - 1]).toBe("Repository chat");
  await chatLink.click();
  await expect(page.getByRole("heading", { name: "Repository chat", exact: true })).toBeVisible();
  if (mobile) await page.getByRole("button", { name: "Open navigation" }).click();
  await expect(chatLink).toHaveAttribute("aria-current", "page");
  if (mobile) await page.getByRole("button", { name: "Close navigation" }).click();

  await composer(page).fill(prompt);
  await composer(page).press("Shift+Enter");
  await composer(page).press("ControlOrMeta+Enter");
  await expect(composer(page)).toHaveValue(prompt + "\n\n");
  expect(server.submissions).toHaveLength(0);
  await composer(page).fill(prompt);
  await composer(page).press("Enter");
  await expect(messages(page).getByText("Answer queued…", { exact: true })).toBeVisible();
  // A short first thread must use the full column, so the message bubble does not wrap early.
  const region = (await page.getByRole("region", { name: "Chat messages" }).boundingBox())!;
  const thread = (await page.getByRole("heading", { name: "Messages" }).locator("..").boundingBox())!;
  expect(thread.width).toBeGreaterThanOrEqual(Math.min(region.width - 8, 736) - 1);
  await expect(send(page)).toHaveCount(0);
  await expect(cancel(page)).toBeVisible();
  expect(server.submissions).toHaveLength(1);
  const submitted = server.submissions[0];
  expect(submitted.question).toBe(prompt);
  expect(submitted.chatId).toMatch(uuid);
  expect(submitted.request_id).toMatch(uuid);
  await expect(page).toHaveURL((url) => url.pathname === chatPage && url.searchParams.get("chat") === submitted.chatId);

  const savedTurn = server.saved.get(submitted.chatId)!.turns[0];
  Object.assign(savedTurn, turn(prompt, "done"));
  await expect(page.getByText(new RegExp(answerText))).toBeVisible({ timeout: 15_000 });
  await page.reload();
  await expect(page.getByText(new RegExp(answerText))).toBeVisible();
  expect(server.submissions).toHaveLength(1);
  expect(server.detailReads.filter((id) => id === submitted.chatId).length).toBeGreaterThanOrEqual(3);
  await page.context().grantPermissions(["clipboard-read", "clipboard-write"]).catch(() => undefined);
  await messages(page).getByRole("button", { name: "Copy answer", exact: true }).click();
  await expect(messages(page).getByRole("button", { name: "Copied" })).toBeVisible();
  await expect(messages(page).getByRole("button", { name: "Copy message" })).toBeAttached();
  await expect(messages(page).locator("time[datetime='" + createdAt + "']").last()).toBeAttached();

  const citation = page.getByRole("link", { name: /src\/review\/queue\.ts/ });
  await page.getByText("Sources (4)", { exact: true }).click();
  const destination = new URL((await citation.getAttribute("href"))!, page.url());
  expect(destination.pathname).toBe(repository + "/code/file");
  expect(destination.searchParams.get("commit_sha")).toBe(revision);
  expect(destination.searchParams.get("path")).toBe(sourcePath);
  expect(destination.searchParams.get("start_byte")).toBe(String(sourceStart));
  await expect(page.getByRole("link", { name: /Review run for pull request #3/ })).toHaveAttribute("href", "/runs/" + savedId);
  await expect(page.getByRole("link", { name: /Security scan of main/ })).toHaveAttribute("href", "/security/scans/" + otherId);

  const screenshotPath = process.env.REPOSITORY_CHAT_SCREENSHOTS;
  await page.getByRole("button", { name: "Artifacts (4)", exact: true }).click();
  const artifactIndex = page.getByRole("dialog", { name: "Saved artifacts" });
  await expect(artifactIndex.getByRole("button")).toHaveText([/Review flow/, /Recent reviews/, /retry-plan\.md/, /review-notes\.txt/]);
  if (screenshotPath) {
    await page.screenshot({ path: `${screenshotPath}/code-mortis-repository-chat-artifacts-${info.project.name}.png`, fullPage: true });
  }
  await artifactIndex.getByRole("button", { name: /retry-plan\.md/ }).click();
  await expect(artifactIndex).toBeHidden();
  const planDialog = page.getByRole("dialog", { name: "retry-plan.md", exact: true });
  await expect(planDialog.getByText("Add a retry test.", { exact: true })).toBeVisible();
  await expect(planDialog.getByText("External note", { exact: true })).toBeVisible();
  await expect(planDialog.getByRole("link", { name: "External note" })).toHaveCount(0);
  const plan = await download(page, planDialog.getByRole("button", { name: "Download retry-plan.md" }));
  expect(plan).toEqual({ name: "retry-plan.md", text: planText });
  await planDialog.getByRole("button", { name: "Close", exact: true }).click();

  // Diagrams and charts render in the answer with their own copy and open actions.
  await page.evaluate(() => {
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: {
      writeText: async (value: string) => { document.body.dataset.copied = value; },
    } });
  });
  const inlineFlow = messages(page).getByRole("region", { name: "Review flow", exact: true });
  await expect(inlineFlow.getByRole("region", { name: "Review flow diagram" })).toBeVisible();
  await inlineFlow.getByRole("button", { name: "Copy Mermaid source" }).click();
  await expect(page.locator("body")).toHaveAttribute("data-copied", 'flowchart TD\n  n0["Queue"]\n  n1["Worker"]\n  n0 --> n1\n');
  await inlineFlow.getByRole("button", { name: "Open artifact" }).click();
  const graphDialog = page.getByRole("dialog", { name: "Review flow", exact: true });
  await expect(graphDialog.getByRole("region", { name: "Review flow diagram" })).toBeVisible();
  const graph = await download(page, graphDialog.getByRole("button", { name: "Download Mermaid" }));
  expect(graph).toEqual({ name: "review-flow.mmd", text: 'flowchart TD\n  n0["Queue"]\n  n1["Worker"]\n  n0 --> n1\n' });
  await graphDialog.getByRole("button", { name: "Close", exact: true }).click();

  const inlineChart = messages(page).getByRole("region", { name: "Recent reviews", exact: true });
  await expect(inlineChart.getByRole("table", { name: "Recent reviews bar chart" })).toBeVisible();
  await inlineChart.getByRole("button", { name: "Open artifact" }).click();
  const chartDialog = page.getByRole("dialog", { name: "Recent reviews", exact: true });
  const chartPreview = chartDialog.getByRole("table", { name: "Recent reviews bar chart" });
  await expect(chartPreview.getByRole("row", { name: "Complete 8" })).toBeVisible();
  await expect(chartPreview.getByRole("row", { name: "Partial 2" })).toBeVisible();
  const chart = await download(page, chartDialog.getByRole("button", { name: "Download CSV" }));
  expect(chart.name).toMatch(/\.csv$/);
  expect(chart.text).toMatch(/"?Complete"?,8/);
  expect(chart.text).toMatch(/"?Partial"?,2/);
  await chartDialog.getByRole("button", { name: "Close", exact: true }).click();
  await messages(page).getByRole("button", { name: /review-notes\.txt/ }).click();
  const fileDialog = page.getByRole("dialog", { name: "review-notes.txt", exact: true });
  await expect(fileDialog.getByText("Queue ownership belongs to the worker.", { exact: true })).toBeVisible();
  const file = await download(page, fileDialog.getByRole("button", { name: "Download review-notes.txt" }));
  expect(file).toEqual({ name: "review-notes.txt", text: "Queue ownership belongs to the worker." });
  await fileDialog.getByRole("button", { name: "Close", exact: true }).click();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(page.viewportSize()!.width);

  if (screenshotPath) {
    await messages(page).evaluate((element) => { element.scrollTop = 0; });
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({ path: `${screenshotPath}/code-mortis-repository-chat-${info.project.name}.png`, fullPage: true });
  }

  // An indexed file opens in a sheet and keeps the chat on the page.
  await citation.click();
  const fileSheet = page.getByRole("dialog", { name: "queue.ts", exact: true });
  const code = fileSheet.getByRole("region", { name: "Indexed source" });
  await expect(code).toContainText("const review = new ReviewQueue();");
  await expect(code).toHaveAttribute("aria-description", "Source lines 42–42");
  await fileSheet.getByRole("button", { name: "First page" }).click();
  await expect(code).toContainText("import { ReviewQueue }");
  expect(new URL(page.url()).pathname).toBe(repository + "/chat");
  await fileSheet.getByRole("button", { name: "Close", exact: true }).click();
  await expect(page.getByText(new RegExp(answerText))).toBeVisible();

  const [graphRequest] = await Promise.all([
    page.waitForRequest((request) => {
      const url = new URL(request.url());
      return url.pathname === "/api/v1" + repository + "/code-graph/view" && url.searchParams.get("commit_sha") === revision;
    }),
    page.getByRole("link", { name: "source-4", exact: true }).click(),
  ]);
  expect(graphRequest.method()).toBe("GET");
  await expect(page.getByRole("heading", { name: "Code graph", exact: true })).toBeVisible();
});

test("retry a lost send response with the same request and cancel the one queued answer", async ({ page }, info) => {
  const server = await mockRepository(page);
  server.loseNextSend = true;
  await page.goto(chatPage);
  await composer(page).fill("Draw a review flowchart.");
  await composer(page).press("Tab");
  await expect(page.getByRole("combobox", { name: /^Scope:/ })).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("combobox", { name: /^Model:/ })).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("combobox", { name: /^Effort:/ })).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(send(page)).toBeFocused();
  await send(page).click();
  await expect(page.getByText(/Could not reach Code Mortis/)).toBeVisible();
  await expect(composer(page)).toHaveValue("Draw a review flowchart.");
  await send(page).click();
  await expect(cancel(page)).toBeVisible();
  await expect(composer(page)).toBeFocused();
  expect(server.submissions).toHaveLength(2);
  expect(server.submissions[1]).toEqual(server.submissions[0]);
  expect(server.submissions[1].output).toBe("auto");
  const chat = server.saved.get(server.submissions[0].chatId)!;
  expect(chat.turns).toHaveLength(1);

  await cancel(page).click();
  await expect(cancel(page)).toHaveCount(0);
  expect(server.cancelCalls).toBe(1);
  await expect(messages(page).getByText("Answer cancelled.", { exact: true })).toBeVisible();
  await composer(page).fill("Check the review settings.");
  await expect(send(page)).toBeEnabled();
});

test("choose a model from any shared connection for the next message", async ({ page }) => {
  const server = await mockRepository(page);
  const catalogs: string[] = [];
  await page.route("**/api/v1/connections**", (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/models")) {
      catalogs.push(path);
      const models = path.includes("/second/") ? ["fast-model", "deep-model"] : ["base-model"];
      return route.fulfill({ json: { models: models.map((id) => ({ id, name: id })) } });
    }
    return route.fulfill({ json: [
      { id: "connection", name: "Team API", kind: "api", model: "base-model" },
      { id: "second", name: "Second API", kind: "api", model: "fast-model" },
    ] });
  });
  await page.goto(chatPage);
  // A disabled icon button still shows its tooltip label.
  await expect(send(page)).toBeDisabled();
  await send(page).hover();
  await expect(page.getByRole("tooltip")).toHaveText("Send (Enter) · New line (Shift+Enter)");
  await page.mouse.move(0, 0);
  const trigger = page.getByRole("combobox", { name: /^Model:/ });
  await expect(trigger).toHaveAccessibleName("Model: base-model");
  expect(catalogs).toHaveLength(0);
  await trigger.click();
  const options = page.getByRole("listbox");
  await expect(options.getByRole("option")).toHaveText(["Default · base-model", "base-model", "fast-model", "deep-model"]);
  await expect(options.getByText("Second API", { exact: true })).toBeVisible();
  await page.getByRole("combobox", { name: "Find a model" }).fill("deep");
  await options.getByRole("option", { name: "deep-model" }).click();
  await expect(trigger).toHaveAccessibleName("Model: deep-model");
  await page.getByRole("combobox", { name: "Effort: Medium" }).click();
  await page.getByRole("option", { name: "High" }).click();
  await expect(page.getByRole("combobox", { name: "Effort: High" })).toBeVisible();
  await composer(page).fill("Explain the queue.");
  await send(page).click();
  await expect.poll(() => server.submissions.length).toBe(1);
  expect(server.submissions[0]).toMatchObject({ connection_id: "second", model: "deep-model", effort: "high" });

  // The model and effort are personal preferences that survive a reload.
  await page.goto(chatPage);
  await expect(page.getByRole("combobox", { name: "Model: deep-model" })).toBeVisible();
  await expect(page.getByRole("combobox", { name: "Effort: High" })).toBeVisible();
  // A remembered connection that this repository does not offer falls back to the default without forgetting it.
  await page.evaluate(() => localStorage.setItem("repository-chat-model", JSON.stringify({ connection_id: "retired", model: "old-model" })));
  await page.reload();
  await expect(page.getByRole("combobox", { name: "Model: base-model" })).toBeVisible();
  expect(await page.evaluate(() => localStorage.getItem("repository-chat-model"))).toContain("retired");
});

test("switch saved chats and clear a displayed answer when repository access is revoked", async ({ page }) => {
  const server = await mockRepository(page);
  const events = await eventServer(page);
  const runningId = crypto.randomUUID();
  try {
    server.saved.set(savedId, { ...summary(savedId, "Flow walkthrough"), turns: [turn(prompt, "done"), {
      ...turn("Explain the next step.", "running"), id: runningId,
    }] });
    server.saved.set(otherId, { ...summary(otherId, "Feature options"), turns: [turn("List design choices.", "cancelled")] });
    await page.goto(chatPage + "?chat=" + savedId);
    await expect(page.getByText(new RegExp(answerText))).toBeVisible();
    await expect(messages(page).getByText("Thinking…", { exact: true })).toBeVisible();
    await expect.poll(() => events.clients.has(runningId)).toBe(true);
    events.emit(runningId, "progress", { phase: "answering", text: "Draft with repository evidence" });
    await expect(messages(page).getByText("Draft with repository evidence")).toBeVisible();

    await page.getByRole("button", { name: "Previous chats" }).click();
    const history = page.getByRole("navigation", { name: "Previous chats" });
    await history.getByRole("link", { name: "Feature options" }).click();
    await expect(page.getByText("List design choices.", { exact: true })).toBeVisible();
    await expect(page.getByText(new RegExp(answerText))).toHaveCount(0);
    await expect.poll(() => events.clients.has(runningId)).toBe(false);

    await page.getByRole("button", { name: "Previous chats" }).click();
    await history.getByRole("link", { name: "Flow walkthrough" }).click();
    await expect(page.getByText(new RegExp(answerText))).toBeVisible();
    await expect(messages(page).getByText("Draft with repository evidence")).toHaveCount(0);
    await expect.poll(() => events.clients.has(runningId)).toBe(true);
    server.denied = true;
    events.emit(runningId, "unavailable", {});
    await expect(page.getByText("Repository access is no longer available.", { exact: true })).toBeVisible({ timeout: 15_000 });
    await expect(page.getByText(new RegExp(answerText))).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Artifacts (4)", exact: true })).toHaveCount(0);
    await expect.poll(() => events.clients.has(runningId)).toBe(false);
  } finally {
    await events.close();
  }
});

test("reuse a failed message with its requested artifact type", async ({ page }) => {
  const server = await mockRepository(page);
  server.saved.set(savedId, { ...summary(savedId, "Feature planning"), turns: [{
    ...turn("Plan a smaller review queue.", "failed", "plan"),
    error: "The selected AI connection is unavailable.",
  }] });
  await page.goto(`${chatPage}?chat=${savedId}`);
  await expect(page.getByText("The selected AI connection is unavailable.", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Use message" }).click();
  await expect(composer(page)).toBeFocused();
  await expect(composer(page)).toHaveValue("Plan a smaller review queue.");
  expect(server.submissions).toHaveLength(0);
  await send(page).click();
  await expect.poll(() => server.submissions.length).toBe(1);
  expect(server.submissions[0].output).toBe("plan");
});

async function eventServer(page: Page) {
  const clients = new Map<string, ServerResponse>();
  const server = createServer((request, response) => {
    const origin = request.headers.origin ?? "http://127.0.0.1:4178";
    response.writeHead(200, {
      "Content-Type": "text/event-stream", "Cache-Control": "no-cache", "Access-Control-Allow-Origin": origin,
    });
    response.write(": connected\n\n");
    const turn = request.url!.split("/").at(-2)!;
    clients.set(turn, response);
    response.on("close", () => { if (clients.get(turn) === response) clients.delete(turn); });
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const address = server.address();
  if (!address || typeof address === "string") throw new Error("Event server has no address");
  await page.addInitScript((base) => {
    const NativeEventSource = window.EventSource;
    window.EventSource = class extends NativeEventSource {
      constructor(url: string | URL, options?: EventSourceInit) {
        super(new URL(url, base), options);
      }
    };
  }, "http://127.0.0.1:" + address.port);
  return {
    clients, emit(turn: string, event: string, value: unknown) {
      clients.get(turn)!.write("event: " + event + "\ndata: " + JSON.stringify(value) + "\n\n");
    },
    close() {
      clients.forEach((client) => client.end());
      server.closeAllConnections();
      return new Promise<void>((resolve) => server.close(() => resolve()));
    },
  };
}

test("stream a plan, answer its questions, and reopen and revise a saved plan", async ({ page }, info) => {
  const server = await mockRepository(page);
  const events = await eventServer(page);
  const clip = process.env.REPOSITORY_CHAT_SCREENSHOTS;
  try {
    await page.goto(chatPage);
    if (clip) await page.screenshot({ path: clip + "/code-mortis-chat-empty-" + info.project.name + ".png" });
    await composer(page).fill("Plan a retry option for the review queue.");
    await send(page).click();
    await expect.poll(() => events.clients.has(turnId)).toBe(true);
    events.emit(turnId, "progress", { phase: "planning", text: "I found the worker and queue entry points." });
    await expect(page.getByText("I found the worker and queue entry points.")).toBeVisible();
    await expect(messages(page).getByText("Preparing the feature plan…", { exact: true })).toBeVisible();
    events.emit(turnId, "progress", { phase: "planning", text: "I found the worker and queue entry points.", retry_at: Date.now() / 1000 + 120 });
    await expect(messages(page).getByText(/^The AI provider is limiting requests\. Trying again at \d/)).toBeVisible();
    events.emit(turnId, "progress", { phase: "planning", text: "I found the worker and queue entry points." });
    await expect(messages(page).getByText("Preparing the feature plan…", { exact: true })).toBeVisible();
    if (clip) await page.screenshot({ path: clip + "/code-mortis-chat-stream-" + info.project.name + ".png" });

    const firstStream = events.clients.get(turnId)!;
    firstStream.end();
    await expect.poll(() => {
      const stream = events.clients.get(turnId);
      return Boolean(stream && stream !== firstStream);
    }).toBe(true);
    events.emit(turnId, "progress", { phase: "checking", text: "I checked the scope of the review worker." });
    await expect(messages(page).getByText("I checked the scope of the review worker.")).toBeVisible();
    await expect(messages(page).getByText("I found the worker and queue entry points.")).toHaveCount(0);

    const saved = server.saved.get(server.submissions[0].chatId)!;
    const first = saved.turns[0];
    expect(first.status).toBe("queued");
    Object.assign(first, { status: "done", answer: {
      message: "Two choices affect the design.",
      citations: [],
      artifacts: [],
      questions: [
        { prompt: "When should retries run?", options: [
          { label: "Manually", description: "A maintainer starts each retry." },
          { label: "Automatically", description: "Retry eligible failures after a delay." },
        ], recommended_index: 0 },
        { prompt: "What limit should the first release use?", options: [], recommended_index: null },
      ],
    } } satisfies Partial<Schema["ChatTurnOut"]>);
    events.emit(turnId, "end", {});
    await expect(page.getByText("I found the worker and queue entry points.")).toHaveCount(0);
    const questions = page.getByRole("form", { name: "Questions for you", exact: true });
    await expect(questions).toBeVisible();
    await expect(questions.getByRole("button", { name: "Send answers" })).toBeDisabled();
    await questions.getByRole("radio", { name: /Manually/ }).check();
    await questions.getByRole("textbox", { name: /What limit/ }).fill("Two attempts");
    if (clip) await page.screenshot({ path: clip + "/code-mortis-chat-questions-" + info.project.name + ".png" });
    await questions.getByRole("button", { name: "Send answers" }).click();
    await expect.poll(() => server.submissions.length).toBe(2);
    expect(server.submissions[1]).toMatchObject({ output: "auto", chatId: saved.id });
    expect(server.submissions[1].question).toContain("When should retries run?\nManually");
    expect(server.submissions[1].question).toContain("What limit should the first release use?\nTwo attempts");

    const planTurn = saved.turns[1];
    await expect.poll(() => events.clients.has(planTurn.id)).toBe(true);
    const plan = { kind: "plan", filename: "review-retries-03000001.md",
      content: "# Review retry plan\n\n## Queue behavior\n\nLimit manual retries to two attempts." } as const;
    Object.assign(planTurn, { status: "done", answer: {
      message: "I saved a plan for manual retries.", citations: [], questions: [], artifacts: [plan],
    } } satisfies Partial<Schema["ChatTurnOut"]>);
    events.emit(planTurn.id, "end", {});
    await expect(messages(page).getByText("I saved a plan for manual retries.")).toBeVisible();
    await messages(page).getByRole("button", { name: /review-retries-03000001\.md/ }).click();
    const planDialog = page.getByRole("dialog", { name: plan.filename, exact: true });
    await expect(planDialog.getByRole("heading", { name: "Queue behavior" })).toBeVisible();
    if (clip) await page.screenshot({ path: clip + "/code-mortis-chat-plan-" + info.project.name + ".png" });
    await planDialog.getByRole("button", { name: "Revise plan" }).click();
    await expect(composer(page)).toBeFocused();
    await expect(composer(page)).toHaveValue("Revise " + plan.filename + "\n\n");
    await composer(page).fill("Revise " + plan.filename + "\n\nMake the retry limit configurable.");
    await send(page).click();
    await expect.poll(() => server.submissions.length).toBe(3);
    expect(server.submissions[2].question).toBe("Revise " + plan.filename + "\n\nMake the retry limit configurable.");
    expect(server.submissions[2].output).toBe("plan");

    const revised = saved.turns[2];
    await expect.poll(() => events.clients.has(revised.id)).toBe(true);
    Object.assign(revised, { status: "done", answer: {
      message: "I saved the revised plan.", citations: [], questions: [],
      artifacts: [{ ...plan, filename: "review-retries-03000002.md", content: "# Revised plan\n\nMake the retry limit configurable." }],
    } } satisfies Partial<Schema["ChatTurnOut"]>);
    events.emit(revised.id, "end", {});
    await page.getByRole("button", { name: "Artifacts (2)", exact: true }).click();
    await page.getByRole("dialog", { name: "Saved artifacts" }).getByRole("button", { name: /03000001/ }).click();
    await expect(planDialog.getByText("Limit manual retries to two attempts.", { exact: true })).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(page.viewportSize()!.width);
  } finally {
    await events.close();
  }
});

const findingId = "existing-finding";
const findingRecord = "historical-result";
const findingPath = "src/historical file#name.ts";
const findingSha = "c".repeat(40);

async function mockFindingDetails(page: Page, kind: "review" | "scan") {
  const repo = { id: 22, installation_id: 10, full_name: "acme/project", private: true,
    active: true, enabled: true, code_graph_enabled: true, connection_id: "connection", settings: {} };
  const saved = { id: findingId, path: findingPath, severity: "high", category: "other", kind: "code",
    title: "Use the shared retry guard", content: "The review recorded a missing guard.", outcome: "present", state: "open",
    source_sha: findingSha, start_line: 17, end_line: 17, evidence: { source_sha: findingSha } };
  if (kind === "review") {
    await page.route("**/api/v1/runs/" + findingRecord, (route) => route.fulfill({ json: {
      repository: repo, can_write: false, occurrences: [{ finding_id: findingId, snapshot: saved, inline_line: 17 }],
      finding_state_counts: { open: 1 },
      pull_request: { id: "pr", repository_id: 22, number: 46, title: "Retry guard refactor", url: "https://github.com/acme/project/pull/46",
        head_ref: "current-branch", head_sha: revision, base_sha: currentRevision, state: "merged", author: "dev" },
      run: { id: findingRecord, pr_id: "pr", engine: "mortis", trigger: "manual", head_sha: findingSha, base_sha: currentRevision, status: "completed",
        publication: "not_applicable", config: {}, progress: {}, stages: {}, report: {}, summary: {},
        created_at: createdAt, started_at: createdAt, finished_at: createdAt },
    } }));
    await page.route("**/api/v1/findings/" + findingId, (route) => route.fulfill({ json: {
      finding: { ...saved, pr_id: "pr", status: "open", last_seen_run_id: "more-recent-run" },
      activities: [], verifications: [],
    } }));
    await page.route("**/api/v1/runs/" + findingRecord + "/findings?**", (route) => route.fulfill({ json: {
      items: [{ finding_id: findingId, snapshot: saved, inline_line: 17 }], outcome_counts: {}, severity_counts: {},
      category_counts: {}, total: 1, registered_total: 1, page: 1, page_size: 10,
    } }));
    return "/runs/" + findingRecord + "?finding=" + findingId;
  }
  await page.route("**/api/v1/security/scans/" + findingRecord, (route) => route.fulfill({ json: {
    repository: repo, can_write: false, finding_state_counts: { open: 1 }, activity: [], activity_count: 0,
    scan: { id: findingRecord, head_sha: findingSha, branch: "release/v1", status: "completed",
      config: { analysis_engine: "mortis" }, progress: {}, stages: {}, coverage: {}, report: {},
      created_at: createdAt, started_at: createdAt, finished_at: createdAt },
  } }));
  await page.route("**/api/v1/security/scans/" + findingRecord + "/report/findings**", (route) => route.fulfill({ json: {
    items: [{ ...saved, finding_id: findingId }], registered_total: 1, total: 1, state_counts: { open: 1 }, page: 1, page_size: 10,
  } }));
  await page.route("**/api/v1/security/findings/" + findingId, (route) => route.fulfill({ json: {
    repository: repo, can_write: false, finding: { ...saved, repository_id: 22, first_scan_id: findingRecord,
      last_scan_id: "more-recent-scan", issue: {}, rotation: null }, observations: [], activity: [],
  } }));
  return "/security/scans/" + findingRecord + "?finding=" + findingId;
}

for (const kind of ["review", "scan"] as const) test("ask about saved " + kind + " finding at its recorded commit", async ({ page }, info) => {
  const server = await mockRepository(page);
  const destination = await mockFindingDetails(page, kind);
  await page.goto(destination);
  const reference = { kind, finding_id: findingId, record_id: findingRecord };
  const ask = page.getByRole("dialog", { name: "Finding details" }).getByRole("link", { name: "Ask about this finding", exact: true });
  await expect(ask).toBeVisible();
  await ask.click();
  await expect(page).toHaveURL((url) => url.pathname === chatPage && url.searchParams.get("finding_type") === kind
    && url.searchParams.get("finding_id") === findingId && url.searchParams.get("record_id") === findingRecord);
  const attachment = page.getByRole("group", { name: "Finding context", exact: true });
  await expect(attachment).toContainText(findingPath);
  await expect(attachment).toContainText(findingSha.slice(0, 7));
  if (kind === "scan") await expect(attachment).toContainText("release/v1");
  await expect(composer(page)).toHaveValue("Explain this finding and where it was detected.");
  expect(server.submissions).toHaveLength(0);
  server.loseNextSend = true;
  const [post] = await Promise.all([
    page.waitForRequest((request) => request.method() === "POST" && new URL(request.url()).pathname.startsWith("/api/v1" + chatsApi + "/")),
    send(page).click(),
  ]);
  expect(post.headers()["x-csrf-token"]).toBe("csrf");
  await expect(page.getByText(/Could not reach Code Mortis/)).toBeVisible();
  await expect(attachment).toContainText(findingPath);
  await send(page).click();
  await expect(cancel(page)).toBeVisible();
  expect(server.submissions).toHaveLength(2);
  expect(server.submissions[0].finding).toEqual(reference);
  expect(server.submissions[1]).toEqual(server.submissions[0]);

  const chat = server.saved.get(server.submissions[0].chatId)!;
  const savedTurn = chat.turns[0];
  Object.assign(savedTurn, { status: "failed", error: "Temporary AI error." });
  await page.goto(chatPage + "?chat=" + chat.id);
  await page.getByRole("button", { name: "Use message", exact: true }).click();
  await send(page).click();
  await expect.poll(() => server.submissions.length).toBe(3);
  expect(server.submissions[2].finding).toEqual(reference);
  expect(server.submissions[2].request_id).not.toBe(server.submissions[0].request_id);

  const retryTurn = chat.turns[1];
  const branch = kind === "scan" ? "release/v1" : "pr/retry-guard";
  Object.assign(retryTurn, { status: "done", answer: {
    message: "This finding is visible at the recorded commit. [source-1] [source-2]", citations: ["source-1", "source-2"], artifacts: [],
  }, sources: [
    { id: "source-1", kind, label: "Recorded finding", finding_id: findingId, record_id: findingRecord,
      path: findingPath, revision: findingSha, branch },
    { id: "source-2", kind: "code", label: "Saved file at finding commit", path: findingPath,
      revision: findingSha, origin: "github", line: 17, branch },
  ] } satisfies Partial<Schema["ChatTurnOut"]>);
  await expect(messages(page).getByText(/This finding is visible at the recorded commit/)).toBeVisible({ timeout: 12000 });
  const reported = messages(page).getByRole("group", { name: "Finding context", exact: true }).last();
  await expect(reported).toContainText(branch);
  await expect(reported).toContainText(findingSha.slice(0, 7));
  const openFinding = reported.getByRole("button", { name: new RegExp(kind === "scan" ? "Security finding" : "Review finding") });
  await openFinding.click();
  const details = page.getByRole("dialog", { name: "Finding details" });
  await expect(details).toContainText(findingPath);
  await page.keyboard.press("Escape");
  await expect(details).toBeHidden();
  await expect(openFinding).toBeFocused();
  await expect(messages(page).getByRole("link", { name: "source-1", exact: true })).toHaveAttribute("href", destination);
  await expect(messages(page).getByRole("link", { name: "source-2", exact: true })).toHaveAttribute("href",
    "https://github.com/acme/project/blob/" + findingSha + "/src/historical%20file%23name.ts#L17");
  await expect(messages(page).getByRole("link", { name: "source-2", exact: true })).toHaveAttribute("target", "_blank");
  if (process.env.REPOSITORY_CHAT_SCREENSHOTS) await page.screenshot({
    path: process.env.REPOSITORY_CHAT_SCREENSHOTS + "/code-mortis-chat-finding-" + kind + "-" + info.project.name + ".png",
  });

  await composer(page).fill("Is the same finding present elsewhere?");
  await send(page).click();
  await expect.poll(() => server.submissions.length).toBe(4);
  expect(server.submissions[3].chatId).toBe(chat.id);
  expect(server.submissions[3].finding).toBeUndefined();
});

test("invalid finding links block unscoped submission", async ({ page }) => {
  const server = await mockRepository(page);
  await page.goto(chatPage + "?finding_type=review&finding_id=" + "f".repeat(37));
  await expect(page.getByRole("heading", { name: "Finding link is invalid", exact: true })).toBeVisible();
  await expect(composer(page)).toBeDisabled();
  await expect(send(page)).toBeDisabled();
  expect(server.submissions).toHaveLength(0);
});

test("explain disabled chat to members", async ({ page, isMobile }) => {
  await mockRepository(page, { enabled: false });
  await page.goto(chatPage);
  await expect(page.getByRole("heading", { name: "Repository chat is disabled" })).toBeVisible();
  await expect(page.getByText("An administrator has turned off chat for this repository.")).toBeVisible();
  // The sidebar keeps the item so members can reach this explanation.
  if (!isMobile) await expect(page.getByRole("navigation", { name: "Repository sections" }).getByRole("link", { name: "Repository chat" })).toBeVisible();
  await expect(composer(page)).toHaveCount(0);
});

test("show admins how to turn on disabled chat", async ({ page }) => {
  await mockRepository(page, { enabled: false });
  await page.route("**/api/v1/auth/me", (route) => route.fulfill({ json: { id: 7, login: "admin", role: "admin", csrf: "csrf", avatar_url: "" } }));
  await page.goto(chatPage);
  await expect(page.getByRole("heading", { name: "Repository chat is disabled" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Open chat settings" })).toHaveAttribute("href", repository + "/settings?tab=chat");
  await expect(composer(page)).toHaveCount(0);
});

test("question answers follow the configured limit and a failed reply keeps the composer", async ({ page }) => {
  const server = await mockRepository(page, { max_question_chars: 60 });
  server.saved.set(savedId, { ...summary(savedId, "Plan retries"), turns: [{ ...turn("Plan retries", "done", "plan"), answer: {
    message: "One choice affects the design.", citations: [], artifacts: [],
    questions: [{ prompt: "What limit should the first release use?", options: [], recommended_index: null }],
  } }] });
  await page.goto(chatPage + "?chat=" + savedId);
  const questions = page.getByRole("form", { name: "Questions for you", exact: true });
  const answer = questions.getByRole("textbox", { name: /What limit/ });
  await expect(answer).toHaveAttribute("maxlength", "60");
  await answer.fill("Two attempts for each failed review");
  await expect(questions.getByRole("alert")).toHaveText("Shorten your answers to 60 characters in total.");
  await expect(questions.getByRole("button", { name: "Send answers" })).toBeDisabled();
  await answer.fill("Two");
  server.loseNextSend = true;
  await questions.getByRole("button", { name: "Send answers" }).click();
  await expect(page.getByText("Could not send message")).toBeVisible();
  expect(server.submissions.at(-1)!.question).toBe("What limit should the first release use?\nTwo");
  await expect(composer(page)).toHaveValue("");
});

test("live answers keep streaming after repeated connection drops", async ({ page }) => {
  await mockRepository(page);
  const events = await eventServer(page);
  try {
    await page.goto(chatPage);
    await composer(page).fill(prompt);
    await send(page).click();
    for (let drop = 0; drop < 4; drop++) {
      await expect.poll(() => events.clients.has(turnId)).toBe(true);
      const stream = events.clients.get(turnId)!;
      events.emit(turnId, "progress", { phase: "answering", text: "Progress after drop " + drop });
      await expect(messages(page).getByText("Progress after drop " + drop)).toBeVisible();
      stream.end();
      await expect.poll(() => {
        const next = events.clients.get(turnId);
        return Boolean(next && next !== stream);
      }, { timeout: 10_000 }).toBe(true);
    }
    events.emit(turnId, "progress", { phase: "checking", text: "Still streaming." });
    await expect(messages(page).getByRole("region", { name: "Live answer" })).toHaveText("Still streaming.");
  } finally {
    await events.close();
  }
});

test("message actions edit, link, retry, and show run details", async ({ page }) => {
  const server = await mockRepository(page);
  server.saved.set(savedId, { ...summary(savedId, "Flow walkthrough"), turns: [turn(prompt, "done")] });
  await page.goto(chatPage + "?chat=" + savedId);
  await expect(page.getByText(new RegExp(answerText))).toBeVisible();

  await page.context().grantPermissions(["clipboard-read", "clipboard-write"]).catch(() => undefined);
  await messages(page).getByRole("button", { name: "Copy link" }).click();
  await expect(messages(page).getByRole("button", { name: "Copied" })).toBeVisible();

  await messages(page).getByRole("button", { name: "Run details" }).click();
  const details = page.getByRole("dialog");
  await expect(details).toContainText("test-model");
  await expect(details).toContainText((1234).toLocaleString());
  await expect(details).toContainText("12.0 s");
  await page.keyboard.press("Escape");

  await messages(page).getByRole("button", { name: "Edit message" }).click();
  await expect(composer(page)).toHaveValue(prompt);
  await composer(page).fill("");

  const download = page.waitForEvent("download");
  await messages(page).getByRole("button", { name: "Download answer" }).click();
  expect((await download).suggestedFilename()).toBe("chat-answer-" + turnId.slice(0, 8) + ".md");

  await messages(page).getByRole("button", { name: "Retry", exact: true }).click();
  await expect.poll(() => server.submissions.length).toBe(1);
  expect(server.submissions[0].question).toBe(prompt);
  expect(server.submissions[0].chatId).toBe(savedId);
});

test("search, rename, and delete saved chats", async ({ page }) => {
  const server = await mockRepository(page);
  server.saved.set(savedId, { ...summary(savedId, "Flow walkthrough"), turns: [turn(prompt, "done")] });
  server.saved.set(otherId, { ...summary(otherId, "Feature options"), turns: [turn("List design choices.", "cancelled")] });
  await page.goto(chatPage + "?chat=" + savedId);
  await expect(page.getByText(new RegExp(answerText))).toBeVisible();
  await page.getByRole("button", { name: "Previous chats" }).click();
  const history = page.getByRole("navigation", { name: "Previous chats" });

  await history.getByRole("searchbox", { name: "Search chats" }).fill("feature");
  await expect(history.getByRole("link", { name: "Flow walkthrough" })).toHaveCount(0);
  await expect(history.getByRole("link", { name: "Feature options" })).toBeVisible();
  await history.getByRole("searchbox", { name: "Search chats" }).fill("missing");
  await expect(history.getByText("No chats match your search.")).toBeVisible();
  await history.getByRole("searchbox", { name: "Search chats" }).fill("");

  await history.getByRole("button", { name: "Actions for Feature options" }).click();
  await page.getByRole("menuitem", { name: "Rename" }).click();
  const title = history.getByRole("textbox", { name: "Chat title" });
  await title.fill("Design choices");
  await title.press("Enter");
  await expect(history.getByRole("link", { name: "Design choices" })).toBeVisible();

  await history.getByRole("button", { name: "Actions for Flow walkthrough" }).click();
  await page.getByRole("menuitem", { name: "Delete" }).click();
  const confirm = page.getByRole("dialog", { name: "Delete this chat?" });
  await expect(confirm).toContainText("Flow walkthrough");
  await confirm.getByRole("button", { name: "Delete chat" }).click();
  await expect(confirm).toHaveCount(0);
  await expect(history.getByRole("link", { name: "Flow walkthrough" })).toHaveCount(0);
  await expect(page).toHaveURL(new RegExp(chatPage + "$"));
  expect(server.saved.has(savedId)).toBe(false);
});

test("show a locked chat with the reason and allow only its deletion", async ({ page }) => {
  const server = await mockRepository(page);
  server.saved.set(savedId, { ...summary(savedId, "Flow walkthrough"), locked: true, turns: [] });
  server.saved.set(otherId, { ...summary(otherId, "Feature options"), turns: [turn("List design choices.", "done")] });
  // A link to the locked chat fails, but the list must still show it and the other chats.
  await page.goto(chatPage + "?chat=" + savedId);
  await expect(page.getByText("Chat unavailable.")).toBeVisible();
  await page.getByRole("button", { name: "Previous chats" }).click();
  const history = page.getByRole("navigation", { name: "Previous chats" });
  await expect(history.getByRole("link", { name: "Feature options" })).toBeVisible();
  const locked = history.getByRole("listitem").filter({ hasText: "Flow walkthrough" });
  await expect(locked).toContainText("Locked because the file policy changed.");
  await expect(locked.getByRole("link")).toHaveCount(0);
  await locked.getByRole("button", { name: "Actions for Flow walkthrough" }).click();
  await expect(page.getByRole("menuitem", { name: "Rename" })).toHaveCount(0);
  await page.getByRole("menuitem", { name: "Delete" }).click();
  await page.getByRole("dialog", { name: "Delete this chat?" }).getByRole("button", { name: "Delete chat" }).click();
  await expect(locked).toHaveCount(0);
  expect(server.saved.has(savedId)).toBe(false);
});

test("list saved artifacts across chats, open one, and go to its chat", async ({ page }) => {
  const server = await mockRepository(page);
  server.saved.set(savedId, { ...summary(savedId, "Flow walkthrough"), turns: [turn(prompt, "done")] });
  await page.goto(chatPage + "?chat=" + savedId);
  await page.getByRole("button", { name: "Artifacts (4)", exact: true }).click();
  await page.getByRole("link", { name: "View all artifacts" }).click();
  await expect(page).toHaveURL(new RegExp(chatPage + "/artifacts$"));
  await expect(page.getByRole("heading", { name: "Chat artifacts" })).toBeVisible();
  const list = page.getByRole("list", { name: "Artifacts" });
  await expect(list.getByRole("listitem")).toHaveCount(4);
  await page.getByRole("combobox", { name: "Kind: All kinds" }).click();
  await page.getByRole("option", { name: "Plans" }).click();
  await expect(page.getByRole("combobox", { name: "Kind: Plans" })).toBeVisible();
  await expect(list.getByRole("listitem")).toHaveCount(1);
  await list.getByRole("button", { name: "Open retry-plan.md" }).click();
  await expect(page.getByRole("dialog").getByRole("heading", { name: "Retry plan" })).toBeVisible();
  await page.keyboard.press("Escape");
  await list.getByRole("link", { name: "Go to chat for retry-plan.md" }).click();
  await expect(page).toHaveURL(new RegExp(chatPage + "\\?chat=" + savedId + "#chat-turn-"));
  await expect(page.getByText(new RegExp(answerText))).toBeVisible();
});

test("explain an empty artifacts page", async ({ page }) => {
  await mockRepository(page);
  await page.goto(chatPage + "/artifacts");
  await expect(page.getByText("No artifacts yet")).toBeVisible();
  await expect(page.getByRole("link", { name: "Open repository chat" })).toHaveAttribute("href", chatPage);
});

test("suggest starter prompts from current findings", async ({ page }) => {
  const server = await mockRepository(page, undefined, {
    security: { state: "scanned", coverage: "complete", freshness: "current", counts: { critical: 1, high: 2, low: 4 } },
    latest_completed_review: { run_id: "run", pull_request_id: "pr", number: 41, head_sha: revision, finished_at: createdAt },
  });
  await page.goto(chatPage);
  await page.getByRole("button", { name: "Explain 3 high-severity security findings" }).click();
  await expect(composer(page)).toHaveValue(/Explain the 3 critical and high security findings/);
  await expect(page.getByRole("button", { name: "Explain the review of PR #41" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Explain the architecture" })).toBeVisible();
  expect(server.submissions).toHaveLength(0);
});

test("show only the default prompts without findings", async ({ page }) => {
  await mockRepository(page, undefined, { security: { state: "scanned", coverage: "complete", freshness: "current", counts: { low: 3 } } });
  await page.goto(chatPage);
  await expect(page.getByRole("button", { name: "Explain the architecture" })).toBeVisible();
  await expect(page.getByRole("button", { name: /high-severity|review of PR/ })).toHaveCount(0);
});

test("offer a new chat when the repository moved past the chat revision", async ({ page }) => {
  const server = await mockRepository(page);
  server.saved.set(savedId, { ...summary(savedId, "Flow walkthrough"), turns: [turn(prompt, "done")] });
  await page.goto(chatPage + "?chat=" + savedId);
  await expect(page.getByText(new RegExp(answerText))).toBeVisible();
  await expect(page.getByText("The repository is now at")).toHaveCount(0);

  server.latest = currentRevision;
  server.saved.set(otherId, { ...summary(otherId, "Feature options"), turns: [turn("List design choices.", "done")] });
  await page.goto(chatPage + "?chat=" + otherId);
  const notice = page.getByRole("status").filter({ hasText: "The repository is now at" });
  await expect(notice).toContainText(currentRevision.slice(0, 7));
  await notice.getByRole("button", { name: "New chat on latest revision" }).click();
  await expect(page).toHaveURL(new RegExp(chatPage + "$"));
  await expect(composer(page)).toHaveValue("List design choices.");
  expect(server.submissions).toHaveLength(0);
});

test("mention files and pull requests in the composer without sending", async ({ page }) => {
  const server = await mockRepository(page);
  await page.goto(chatPage);
  const suggestions = page.getByRole("listbox", { name: "Mention suggestions" });
  await composer(page).pressSequentially("Check @ma");
  await expect(composer(page)).toHaveAttribute("aria-expanded", "true");
  const file = suggestions.getByRole("option", { name: "backend/app/main.py" });
  await expect(file).toHaveAttribute("aria-selected", "true");
  await expect(composer(page)).toHaveAttribute("aria-activedescendant", (await file.getAttribute("id"))!);
  await composer(page).press("Enter");
  await expect(composer(page)).toHaveValue("Check `backend/app/main.py` ");
  await expect(suggestions).toBeHidden();
  expect(server.submissions).toHaveLength(0);
  // A new chat searches the current indexed revision once typing pauses.
  expect(server.fileSearches).toEqual([currentRevision + ":ma"]);

  await composer(page).pressSequentially("and @#12");
  await expect(suggestions.getByRole("option")).toHaveText(["#12 Retry failed reviews"]);
  // Pull requests past the first page are found by a server search.
  await expect.poll(() => server.pullSearches).toContain("#12");
  await composer(page).press("Tab");
  await expect(composer(page)).toHaveValue("Check `backend/app/main.py` and PR #12 ");
  await composer(page).pressSequentially("@ma");
  await expect(suggestions).toBeVisible();
  await composer(page).press("Escape");
  await expect(suggestions).toBeHidden();
  await composer(page).press("Enter");
  await expect.poll(() => server.submissions.length).toBe(1);
  expect(server.submissions[0].question).toBe("Check `backend/app/main.py` and PR #12 @ma");
  // A saved chat searches its pinned revision.
  await expect(cancel(page)).toBeVisible();
  await expect(composer(page)).toHaveValue("");
  await expect(composer(page)).not.toHaveAttribute("readonly");
  await composer(page).pressSequentially("@doc");
  await expect(page.getByRole("option", { name: "docs/manual.md" })).toBeVisible();
  expect(server.fileSearches.at(-1)).toBe(revision + ":doc");
});

test("ask about a pull request and keep its scope in the saved chat", async ({ page }) => {
  const server = await mockRepository(page);
  await page.goto(chatPage + "?pr=pr-12");
  await expect(page.getByRole("heading", { name: "Ask about PR #12" })).toBeVisible();
  await expect(page.getByText("Retry failed reviews · Answers use the changes in this pull request.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Explain the architecture" })).toHaveCount(0);
  await page.getByRole("button", { name: "Summarize these changes" }).click();
  await page.getByRole("button", { name: "Send" }).click();
  await expect.poll(() => server.submissions.length).toBe(1);
  expect(server.submissions[0]).toMatchObject({ pull_request_id: "pr-12" });
  expect(server.submissions[0].branch).toBeUndefined();
  await expect(page.getByText("PR #12 · head")).toBeVisible();
  await expect(page.getByRole("combobox", { name: /^Scope:/ })).toHaveCount(0);

  await page.getByRole("button", { name: "Previous chats" }).click();
  await expect(page.getByRole("navigation", { name: "Previous chats" }).getByText("PR #12")).toBeVisible();
});

test("ignore a pull request id that is not one path segment", async ({ page }) => {
  await mockRepository(page);
  await page.goto(chatPage + "?pr=" + encodeURIComponent("../settings"));
  await expect(page.getByRole("combobox", { name: "Scope: Default branch" })).toBeVisible();
});

test("choose a branch scope before the first message", async ({ page }) => {
  const server = await mockRepository(page);
  await page.goto(chatPage);
  await page.getByRole("combobox", { name: "Scope: Default branch" }).click();
  await page.getByRole("option", { name: "fix/retries" }).click();
  await expect(page).toHaveURL(/\?branch=fix%2Fretries$/);
  await expect(page.getByRole("heading", { name: "Ask about branch fix/retries" })).toBeVisible();
  // The branch head is not known yet, so the composer does not suggest default branch files.
  await composer(page).pressSequentially("@ma");
  await expect.poll(() => server.pullSearches).toContain("ma");
  expect(server.fileSearches).toEqual([]);
  await composer(page).fill("What changed?");
  await page.getByRole("button", { name: "Send" }).click();
  await expect.poll(() => server.submissions.length).toBe(1);
  expect(server.submissions[0]).toMatchObject({ branch: "fix/retries" });
  await expect(page.getByText("Branch fix/retries · head")).toBeVisible();

  await page.goto(chatPage);
  await page.getByRole("combobox", { name: "Scope: Default branch" }).click();
  await page.getByRole("combobox", { name: "Find a pull request or branch" }).fill("retry");
  await expect.poll(() => server.pullSearches).toContain("retry");
  await page.getByRole("option", { name: "#12 Retry failed reviews" }).click();
  await expect(page).toHaveURL(/\?pr=pr-12$/);
});

test("open all artifacts from a chat without its own artifacts", async ({ page }) => {
  await mockRepository(page);
  await page.goto(chatPage);
  await page.getByRole("button", { name: "Artifacts", exact: true }).click();
  const popover = page.getByRole("dialog", { name: "Saved artifacts" });
  await expect(popover).toContainText("This chat has no saved artifacts yet.");
  await popover.getByRole("link", { name: "View all artifacts" }).click();
  await expect(page).toHaveURL(new RegExp(chatPage + "/artifacts$"));
});

test("truncate long chat titles in the history without horizontal scrolling", async ({ page }) => {
  const server = await mockRepository(page);
  const title = "Explain why the review queue retries every failed provider call ".repeat(4).trim();
  server.saved.set(savedId, { ...summary(savedId, title), branch: "feature/a-very-long-branch-name-for-history", turns: [turn(prompt, "done")] });
  await page.goto(chatPage);
  await page.getByRole("button", { name: "Previous chats" }).click();
  const history = page.getByRole("navigation", { name: "Previous chats" });
  await expect(history.getByRole("link", { name: new RegExp(title.slice(0, 30)) })).toBeVisible();
  const overflow = await history.locator("ul").evaluate((list) => list.scrollWidth - list.clientWidth);
  expect(overflow).toBeLessThanOrEqual(0);
  await expect(history.getByRole("button", { name: "Actions for " + title })).toBeInViewport();
});

test("show a flow diagram at full height without its own vertical scrollbar", async ({ page }) => {
  const server = await mockRepository(page);
  const nodes = Array.from({ length: 14 }, (_, index) => "Step " + (index + 1));
  const diagram: Schema["ChatDiagram"] = { kind: "diagram", title: "Long flow", nodes,
    edges: nodes.slice(1).map((_, index) => ({ source: index, target: index + 1 })) };
  server.saved.set(savedId, { ...summary(savedId, "Flow"), turns: [{ ...turn(prompt, "done"),
    answer: { ...answer, artifacts: [diagram] } }] });
  await page.goto(chatPage + "?chat=" + savedId);
  await page.getByRole("button", { name: "Artifacts (1)" }).click();
  await page.getByRole("dialog", { name: "Saved artifacts" }).getByRole("button", { name: /Long flow/ }).click();
  const region = page.getByRole("region", { name: "Long flow diagram" });
  await expect(region).toBeVisible();
  const { scroll, client } = await region.evaluate((element) => ({ scroll: element.scrollHeight, client: element.clientHeight }));
  expect(scroll).toBeLessThanOrEqual(client);
  expect(client).toBeGreaterThan(512);
});

test("draw mermaid blocks in a markdown file as images and keep the source", async ({ page }) => {
  const server = await mockRepository(page);
  const content = "# Architecture\n\n```mermaid\nflowchart TB\n  Browser --> API\n  API --> Worker\n```\n\nUnlabeled:\n\n```\ngraph LR\n  A --> B\n```\n\n```mermaid\nflowchart TB\n  API --> Dist[fallback<br/>/{path:path} -> index.html]\n  API --> DB[(Postgres)]\n```\n\n```mermaid\nflowchart TB\n  A -->\n```\n\n```mermaid\n---\ntitle: Flow\n---\nflowchart TB\n  A --> B\n```\n\n```mermaid\npie title Pets\n  \"Dogs\" : 386\n  \"Cats\" : 85\n```\n\n```\ngraph traversal is O(n)\n```\n";
  server.saved.set(savedId, { ...summary(savedId, "Architecture"), turns: [{ ...turn(prompt, "done"),
    answer: { ...answer, artifacts: [{ kind: "file", filename: "architecture.md", content }] } }] });
  await page.goto(chatPage + "?chat=" + savedId);
  await page.getByRole("button", { name: "Artifacts (1)" }).click();
  await page.getByRole("dialog", { name: "Saved artifacts" }).getByRole("button", { name: /architecture\.md/ }).click();
  const sheet = page.getByRole("dialog").filter({ has: page.getByRole("heading", { name: "Architecture" }) });
  const images = sheet.getByAltText(/^Diagram\./);
  await expect(images).toHaveCount(5);
  await expect(sheet.getByText("graph traversal is O(n)")).toBeVisible();
  for (const image of await images.all()) {
    expect(await image.getAttribute("src")).toMatch(/^data:image\/svg\+xml/);
    await expect.poll(() => image.evaluate((element: HTMLImageElement) => element.naturalWidth)).toBeGreaterThan(0);
  }
  await expect(sheet.getByText(/This diagram could not be drawn \(Parse error on line \d+:?\)\. Its Mermaid source is below\./)).toBeVisible();
  for (const image of await images.all()) await expect(image).toBeVisible();
  await expect(page.locator("svg[id^=markdown-diagram]")).toHaveCount(0);
});

test("page through saved artifacts", async ({ page }) => {
  const server = await mockRepository(page);
  const files = Array.from({ length: 27 }, (_, index) => ({ kind: "file" as const, filename: `note-${index + 1}.txt`, content: "x" }));
  server.saved.set(savedId, { ...summary(savedId, "Notes"), turns: files.map((file, index) => ({ ...turn(prompt, "done"),
    id: crypto.randomUUID(), answer: { ...answer, artifacts: [file] } })) });
  await page.goto(chatPage + "/artifacts");
  const list = page.getByRole("list", { name: "Artifacts" });
  await expect(list.getByRole("listitem")).toHaveCount(25);
  const pages = page.getByRole("navigation", { name: "artifacts pagination" });
  await expect(pages).toContainText("Page 1 of 2 · 27 total");
  await pages.getByRole("button", { name: "Next artifacts" }).click();
  await expect(list.getByRole("listitem")).toHaveCount(2);
  await expect(list).toContainText("note-27.txt");
  await expect(pages).toContainText("Page 2 of 2");
  await page.getByRole("combobox", { name: "Kind: All kinds" }).click();
  await page.getByRole("option", { name: "Charts" }).click();
  await expect(page.getByText("No artifacts of this kind")).toBeVisible();
});

test("highlight code files in the artifact sheet", async ({ page }) => {
  const server = await mockRepository(page);
  server.saved.set(savedId, { ...summary(savedId, "Code"), turns: [{ ...turn(prompt, "done"),
    answer: { ...answer, artifacts: [{ kind: "file", filename: "retry.py", content: "def retry(attempts):\n    return attempts + 1\n" }] } }] });
  await page.goto(chatPage + "?chat=" + savedId);
  await page.getByRole("button", { name: "Artifacts (1)" }).click();
  await page.getByRole("dialog", { name: "Saved artifacts" }).getByRole("button", { name: /retry\.py/ }).click();
  const code = page.getByRole("region", { name: "retry.py" });
  await expect(code.locator("code.language-python .hljs-keyword").first()).toHaveText("def");
  await expect(code.locator("[data-slot=code-line-numbers]")).toHaveText("1\n2");
});

const proposals: Schema["ChatRuleSet"] = { kind: "rules", title: "Proposed rules", rules: [
  { name: "Validate queue input", instructions: "Check that queued jobs validate their payload.", globs: ["src/review/**"],
    files: [], glob: "", active: true, rationale: "The queue accepts external payloads.", citations: ["source-1"] },
  { name: "Existing", instructions: "Already saved.", globs: [], files: [sourcePath], glob: "", active: true,
    rationale: "Duplicate of a saved rule.", citations: ["source-1"] },
] };
const savedRule: Schema["StoredReviewRule"] = { name: "Existing", instructions: "Already saved.", glob: "", files: [sourcePath], active: true };

async function asAdmin(page: Page) {
  await page.route("**/api/v1/auth/me", (route) => route.fulfill({ json: { id: 7, login: "developer", role: "admin", csrf: "csrf", avatar_url: "" } }));
}

// The mocked endpoint applies a batch in order, like the server.
async function mockRuleSaves(page: Page) {
  const puts: Schema["ReviewRulesBatch"][] = [];
  await page.route("**/api/v1/repositories/22/review-rules", (route) => {
    const body = route.request().postDataJSON() as Schema["ReviewRulesBatch"];
    puts.push(body);
    const next = [...body.expected_rules];
    for (const change of body.changes) {
      if (change.operation === "add") next.push(change.rule);
      else if (change.operation === "edit") next[change.index] = change.rule;
      else next.splice(change.index, 1);
    }
    return route.fulfill({ json: next });
  });
  return puts;
}

async function openRules(page: Page) {
  await page.goto(chatPage + "?chat=" + savedId);
  await page.getByRole("button", { name: "Artifacts (1)" }).click();
  const entry = page.getByRole("dialog", { name: "Saved artifacts" }).getByRole("button", { name: /Proposed rules/ });
  await expect(entry.locator("svg.lucide-list-checks")).toHaveCount(1);
  await entry.click();
  return page.getByRole("dialog").filter({ has: page.getByRole("heading", { name: "Proposed rules" }) });
}

test("admins add proposed review rules from a chat one at a time", async ({ page }) => {
  const server = await mockRepository(page, undefined, { review_rules: [savedRule] });
  server.saved.set(savedId, { ...summary(savedId, "Rules"), turns: [{ ...turn(prompt, "done", "rules"), answer: { ...answer, artifacts: [proposals] } }] });
  await asAdmin(page);
  const puts = await mockRuleSaves(page);
  const sheet = await openRules(page);
  await expect(sheet.getByText("The queue accepts external payloads.")).toBeVisible();
  await expect(sheet.getByRole("button", { name: "Added Existing" })).toBeDisabled();
  await sheet.getByRole("button", { name: "Add rule Validate queue input" }).click();
  await expect(sheet.getByRole("button", { name: "Added Validate queue input" })).toBeDisabled();
  expect(puts).toEqual([{ expected_rules: [savedRule], changes: [{ operation: "add", rule: {
    name: "Validate queue input", instructions: "Check that queued jobs validate their payload.", glob: "",
    files: [], globs: ["src/review/**"], active: true } }] }]);
  const file = await download(page, sheet.getByRole("button", { name: "Download JSON" }));
  expect(file.name).toBe("proposed-rules.json");
  expect(JSON.parse(file.text)).toEqual(proposals.rules);
});

test("members see proposed review rules without an add action", async ({ page }) => {
  const server = await mockRepository(page, undefined, { review_rules: [] });
  server.saved.set(savedId, { ...summary(savedId, "Rules"), turns: [{ ...turn(prompt, "done", "rules"), answer: { ...answer, artifacts: [proposals] } }] });
  const sheet = await openRules(page);
  await expect(sheet.getByRole("heading", { name: "Validate queue input" })).toBeVisible();
  await expect(sheet.getByRole("button", { name: /Add rule|Added/ })).toHaveCount(0);
});

test("suggest rules opens a prefilled rules request that waits for Send", async ({ page }) => {
  const server = await mockRepository(page, undefined, { review_rules: [] });
  await asAdmin(page);
  await page.goto(repository + "/custom-rules");
  await page.getByRole("link", { name: "Suggest rules" }).click();
  await expect(page).toHaveURL(new RegExp(chatPage + "$"));
  await expect(composer(page)).toHaveValue("Propose review rules for this repository.");
  expect(server.submissions).toHaveLength(0);
  await send(page).click();
  await expect.poll(() => server.submissions.length).toBe(1);
  expect(server.submissions[0]).toMatchObject({ output: "rules", question: "Propose review rules for this repository." });
  await page.getByRole("button", { name: "New chat", exact: true }).first().click();
  await expect(composer(page)).toHaveValue("");
});

test("a replaced rules suggestion sends an automatic question and does not return after reload", async ({ page }) => {
  const server = await mockRepository(page, undefined, { review_rules: [] });
  await asAdmin(page);
  await page.goto(repository + "/custom-rules");
  await page.getByRole("link", { name: "Suggest rules" }).click();
  await composer(page).fill("How does the webhook handler validate signatures?");
  await send(page).click();
  await expect.poll(() => server.submissions.length).toBe(1);
  expect(server.submissions[0]).toMatchObject({ output: "auto" });
  await page.reload();
  await page.getByRole("button", { name: "New chat", exact: true }).first().click();
  await expect(composer(page)).toHaveValue("");
});

const keep: Schema["StoredReviewRule"] = { name: "SSRF checks", instructions: "Check provider URLs.", glob: "", globs: ["core/*.py"], files: [], active: false };
const twin: Schema["StoredReviewRule"] = { name: "SSRF twin", instructions: "Also check provider URLs.", glob: "", files: [], active: true };
const other: Schema["StoredReviewRule"] = { name: "Other", instructions: "Unrelated.", glob: "", files: [], active: true };
const copy = (rule: Schema["StoredReviewRule"]) => ({ name: rule.name, instructions: rule.instructions, globs: rule.globs ?? [], files: rule.files ?? [] });
// The model repeats its first pattern in the legacy glob field; the save sends each pattern once.
const merged = { name: "SSRF checks", instructions: "Check provider URLs and their redirects.", glob: "core/*.py", globs: ["core/*.py"], files: [], active: true };
const cleanup: Schema["ChatRuleSet"] = { kind: "rules", title: "Proposed rules", rules: [proposals.rules[0]], changes: [
  { operation: "edit", target: "source-2", rule: merged, rationale: "Merge the twin into the kept rule.", citations: ["source-1"], saved: copy(keep) },
  { operation: "delete", target: "source-3", rule: null, rationale: "Covered by the merged rule.", citations: ["source-1"], saved: copy(twin) },
] };

async function openCleanup(page: Page, rules: Schema["StoredReviewRule"][], artifact = cleanup) {
  const server = await mockRepository(page, undefined, { review_rules: rules });
  server.saved.set(savedId, { ...summary(savedId, "Rules"), turns: [{ ...turn(prompt, "done", "rules"), answer: { ...answer, artifacts: [artifact] } }] });
  await asAdmin(page);
  const puts = await mockRuleSaves(page);
  return { puts, sheet: await openRules(page) };
}

test("admins apply every proposed rule change in one confirmed save", async ({ page }) => {
  const { puts, sheet } = await openCleanup(page, [keep, other, twin]);
  await expect(sheet.getByText("Check provider URLs and their redirects.")).toBeVisible();
  await expect(sheet.getByText("3 changes are ready to apply.")).toBeVisible();
  await sheet.getByRole("button", { name: "Apply all" }).click();
  const confirm = page.getByRole("dialog", { name: "Apply 3 rule changes?" });
  await expect(confirm.getByRole("listitem")).toHaveText(["Edit SSRF checks", "Delete SSRF twin", "Add Validate queue input"]);
  expect(puts).toHaveLength(0);
  await confirm.getByRole("button", { name: "Apply changes" }).click();
  await expect(confirm).toHaveCount(0);
  // Edits keep the saved active state; the delete uses the live index of the matching rule.
  expect(puts).toEqual([{ expected_rules: [keep, other, twin], changes: [
    { operation: "edit", index: 0, rule: { ...merged, glob: "", active: false } },
    { operation: "delete", index: 2 },
    { operation: "add", rule: { ...proposals.rules[0], rationale: undefined, citations: undefined, active: true } },
  ].map((change) => JSON.parse(JSON.stringify(change))) }]);
  await expect(sheet.getByRole("button", { name: "Applied SSRF checks" })).toBeDisabled();
  await expect(sheet.getByRole("button", { name: "Applied SSRF twin" })).toBeDisabled();
  await expect(sheet.getByRole("button", { name: "Added Validate queue input" })).toBeDisabled();
  await expect(sheet.getByRole("button", { name: "Apply all" })).toHaveCount(0);
});

test("a single delete asks first and a changed saved rule cannot be targeted", async ({ page }) => {
  const { puts, sheet } = await openCleanup(page, [keep, { ...twin, instructions: "Edited after the answer." }]);
  await expect(sheet.getByText("Some saved rules changed after this answer.", { exact: false })).toBeVisible();
  await expect(sheet.getByRole("button", { name: "Apply all" })).toBeDisabled();
  await expect(sheet.getByRole("button", { name: "Delete rule SSRF twin" })).toBeDisabled();
  await expect(sheet.getByText("This saved rule changed after the answer. Ask the chat again.")).toBeVisible();
  await sheet.getByRole("button", { name: "Edit rule SSRF checks" }).click();
  // An edit can weaken a rule as much as a delete, so it is confirmed too.
  expect(puts).toHaveLength(0);
  await page.getByRole("dialog", { name: "Edit SSRF checks?" }).getByRole("button", { name: "Apply edit" }).click();
  await expect(sheet.getByRole("button", { name: "Applied SSRF checks" })).toBeDisabled();
  expect(puts).toEqual([{ expected_rules: [keep, { ...twin, instructions: "Edited after the answer." }],
    changes: [{ operation: "edit", index: 0, rule: { ...merged, glob: "", active: false } }] }]);
});

const firstTwin = { ...twin, rule_id: "11111111-1111-4111-8111-111111111111" };
const secondTwin = { ...twin, rule_id: "22222222-2222-4222-8222-222222222222" };
const dedupe: Schema["ChatRuleSet"] = { kind: "rules", title: "Proposed rules",
  rules: [{ ...proposals.rules[0], name: "ssrf twin" }], changes: [{ operation: "delete", target: "source-3", rule: null,
    rationale: "Duplicate.", citations: ["source-1"], saved: { ...copy(twin), rule_id: secondTwin.rule_id } }] };

test("a change targets its saved rule by ID among identical copies", async ({ page }) => {
  const { puts, sheet } = await openCleanup(page, [firstTwin, secondTwin], dedupe);
  // A different rule with a saved rule's name was not added.
  await expect(sheet.getByRole("button", { name: "Name in use: ssrf twin" })).toBeDisabled();
  await sheet.getByRole("button", { name: "Delete rule SSRF twin" }).click();
  await page.getByRole("dialog", { name: "Delete SSRF twin?" }).getByRole("button", { name: "Delete rule" }).click();
  await expect(sheet.getByRole("button", { name: "Applied SSRF twin" })).toBeDisabled();
  expect(puts).toEqual([{ expected_rules: [firstTwin, secondTwin], changes: [{ operation: "delete", index: 1 }] }]);
});

test("a reopened answer shows earlier changes as applied, not stale", async ({ page }) => {
  const { sheet } = await openCleanup(page, [firstTwin], dedupe);
  await expect(sheet.getByRole("button", { name: "Applied SSRF twin" })).toBeDisabled();
  await expect(sheet.getByText("This saved rule changed after the answer.", { exact: false })).toHaveCount(0);
});

test("deleting one saved rule from a chat needs confirmation", async ({ page }) => {
  const { puts, sheet } = await openCleanup(page, [twin]);
  await sheet.getByRole("button", { name: "Delete rule SSRF twin" }).click();
  const confirm = page.getByRole("dialog", { name: "Delete SSRF twin?" });
  await confirm.getByRole("button", { name: "Cancel" }).click();
  expect(puts).toHaveLength(0);
  await sheet.getByRole("button", { name: "Delete rule SSRF twin" }).click();
  await confirm.getByRole("button", { name: "Delete rule" }).click();
  await expect(sheet.getByRole("button", { name: "Applied SSRF twin" })).toBeDisabled();
  expect(puts).toEqual([{ expected_rules: [twin], changes: [{ operation: "delete", index: 0 }] }]);
});

test("a rule list changed during confirmation closes the dialog instead of retrying stale positions", async ({ page }) => {
  const { puts, sheet } = await openCleanup(page, [keep, other, twin]);
  await page.route("**/api/v1/repositories/22/review-rules", (route) => {
    puts.push(route.request().postDataJSON());
    return route.fulfill({ status: 409, json: { detail: "Review rules changed while you were editing. Reload settings and try again." } });
  });
  await sheet.getByRole("button", { name: "Apply all" }).click();
  await page.getByRole("dialog", { name: "Apply 3 rule changes?" }).getByRole("button", { name: "Apply changes" }).click();
  await expect(page.getByRole("dialog", { name: "Apply 3 rule changes?" })).toHaveCount(0);
  await expect(sheet.getByRole("alert")).toContainText("Review rules changed while you were editing.");
  expect(puts).toHaveLength(1);
});

test("a cited custom rule links to the repository rules page", async ({ page }) => {
  const server = await mockRepository(page, undefined, { review_rules: [keep] });
  const cited = { message: "Rule 1 is narrow. [source-9]", citations: ["source-9"], questions: [], artifacts: [] };
  server.saved.set(savedId, { ...summary(savedId, "Rules"), turns: [{ ...turn(prompt, "done"), answer: cited,
    sources: [{ id: "source-9", kind: "rule", label: "Custom review rule 1: SSRF checks" }] }] });
  await page.goto(chatPage + "?chat=" + savedId);
  await expect(page.getByRole("link", { name: "source-9" })).toHaveAttribute("href", repository + "/custom-rules");
  await page.getByText("Sources (1)", { exact: true }).click();
  await expect(page.getByRole("link", { name: /Custom review rule 1: SSRF checks.*Custom rule/ })).toHaveAttribute("href", repository + "/custom-rules");
});

test("confirm a proposed review action and send a suggested follow-up", async ({ page }) => {
  const server = await mockRepository(page);
  const action: Schema["ChatAction"] = { kind: "action", action: "start_review", title: "Review PR #12", target: null, status: null,
    rationale: "This pull request has no review yet.", resolved: { pull_request_id: "pr-12", pull_number: 12 } };
  server.saved.set(savedId, { ...summary(savedId, "Actions"), turns: [{ ...turn(prompt, "done"),
    answer: { ...answer, artifacts: [action], suggestions: ["Which files changed?"] } }] });
  const runs: unknown[] = [];
  await page.route("**/api/v1/pulls/pr-12/runs", (route) => {
    runs.push(route.request().postDataJSON());
    return route.fulfill({ status: 202, json: { id: "run-1" } });
  });
  await page.goto(chatPage + "?chat=" + savedId);
  const card = page.getByRole("region", { name: "Review PR #12" });
  await expect(card.getByText("This pull request has no review yet.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Artifacts", exact: true })).toBeVisible();
  await card.getByRole("button", { name: "Start review" }).click();
  const dialog = page.getByRole("dialog", { name: "Review PR #12" });
  await dialog.getByRole("button", { name: "Start review" }).click();
  await expect(dialog).toBeHidden();
  expect(runs).toEqual([{}]);
  await expect(page.getByText("Review started")).toBeVisible();
  await page.getByRole("group", { name: "Suggested follow-up questions" }).getByRole("button", { name: "Which files changed?" }).click();
  await expect.poll(() => server.submissions.at(-1)?.question).toBe("Which files changed?");
});

test("triage a security finding from a proposed action with its current version", async ({ page }) => {
  const server = await mockRepository(page);
  const action: Schema["ChatAction"] = { kind: "action", action: "set_finding_status", title: "Mark the redirect a false positive",
    target: "source-3", status: "false_positive", rationale: "Redirects are allow-listed.",
    resolved: { finding_id: "scan-finding", finding_kind: "scan", record_id: otherId, label: "Open redirect", path: "src/redirect.ts", severity: "high" } };
  server.saved.set(savedId, { ...summary(savedId, "Triage"), turns: [{ ...turn(prompt, "done"), answer: { ...answer, artifacts: [action] } }] });
  const patches: unknown[] = [];
  await page.route("**/api/v1/security/findings/scan-finding", (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: { finding: { id: "scan-finding", version: 4, state: "accepted_risk" } } });
    patches.push(route.request().postDataJSON());
    return route.fulfill({ json: { id: "scan-finding", version: 5 } });
  });
  await page.goto(chatPage + "?chat=" + savedId);
  await page.getByRole("region", { name: action.title }).getByRole("button", { name: "Mark false positive" }).click();
  const dialog = page.getByRole("dialog", { name: action.title });
  // The model's rationale is only a hint; the person writes the reason saved under their name.
  const reason = dialog.getByRole("textbox", { name: "Reason" });
  await expect(reason).toHaveValue("");
  await expect(reason).toHaveAttribute("placeholder", "Redirects are allow-listed.");
  await reason.fill("Allow-listed in redirect.ts.");
  // The dialog names the record the server resolved and its live state, not only the model's title.
  const facts = dialog.getByRole("definition");
  await expect(facts).toHaveText(["Open redirect", "src/redirect.ts", "high", "accepted risk"]);
  await expect(dialog.getByRole("link", { name: "Open finding" })).toHaveAttribute("href", "/security/scans/" + otherId + "?finding=scan-finding");
  await dialog.getByRole("button", { name: "Mark false positive" }).dblclick();
  await expect(dialog).toBeHidden();
  expect(patches).toEqual([{ state: "false_positive", reason: "Allow-listed in redirect.ts.", version: 4 }]);
  await expect(page.getByText("Finding status change requested")).toBeVisible();
});


test("show context citations as plain pills and code-formatted citations as citations", async ({ page }) => {
  const server = await mockRepository(page);
  const context: Schema["ChatSource"] = { id: "source-5", label: "Repository and chat revision", kind: "context", revision };
  server.saved.set(savedId, { ...summary(savedId, "Citations"), turns: [{ ...turn(prompt, "done"), sources: [...sources, context],
    answer: { ...answer, artifacts: [], citations: ["source-3", "source-5"],
      message: "Pinned revision [source-5]. The latest scan was cancelled `source-3`." } }] });
  await page.goto(chatPage + "?chat=" + savedId);
  const reply = messages(page).getByRole("article");
  await expect(reply.getByText("source-5", { exact: true })).toBeVisible();
  await expect(reply.getByRole("link", { name: "source-5" })).toHaveCount(0);
  await expect(reply.getByRole("link", { name: "source-3" })).toHaveAttribute("href", "/security/scans/" + otherId);
  await expect(reply.getByText("[source-5]")).toHaveCount(0);
  await expect(reply.locator("code", { hasText: "source-3" })).toHaveCount(0);
});


test("a scan proposed in a branch chat says it scans the default branch", async ({ page }) => {
  const server = await mockRepository(page);
  const action: Schema["ChatAction"] = { kind: "action", action: "start_scan", title: "Run a security scan", target: null, status: null,
    rationale: "No completed scan covers the current code.", resolved: {} };
  server.saved.set(savedId, { ...summary(savedId, "Branch"), branch: "fix/retries",
    turns: [{ ...turn(prompt, "done"), answer: { ...answer, artifacts: [action] } }] });
  await page.goto(chatPage + "?chat=" + savedId);
  const card = page.getByRole("region", { name: "Run a security scan" });
  await expect(card).toContainText("Scans the default branch, not fix/retries.");
  await expect(card.getByRole("button", { name: "Run scan" })).toBeEnabled();
});
