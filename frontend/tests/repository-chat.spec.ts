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
  return { id, title, commit_sha: revision, created_at: createdAt };
}

function turn(question: string, status = "queued", output: Schema["ChatTurnOut"]["output"] = "auto"): Schema["ChatTurnOut"] {
  return { id: turnId, question, output, status, error: null, answer: status === "done" ? answer : null,
    sources: status === "done" ? sources : [], created_at: createdAt,
    ...(status === "done" ? { finished_at: "2026-11-28T12:00:12Z", usage: { model: "test-model", tokens: 1234 } } : {}) };
}

type Submission = Schema["ChatInput"] & { chatId: string };

async function mockRepository(page: Page, chatSettings?: Partial<Schema["ChatSettings"]>) {
  const saved = new Map<string, Schema["ChatDetail"]>();
  const requests = new Map<string, Schema["ChatTurnOut"]>();
  const state = {
    saved, submissions: [] as Submission[], detailReads: [] as string[], cancelCalls: 0,
    denied: false, loseNextSend: false,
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
        ...(chatSettings ? { chat_settings: chatSettings } : {}) }] });
    }
    if (path === repository + "/code-graph/view") {
      const commit = url.searchParams.get("commit_sha") ?? currentRevision;
      return route.fulfill({ json: { status: "ready", commit_sha: commit, observed_sha: currentRevision,
        branch: commit === currentRevision ? "main" : null,
        snapshot_id: "snapshot-" + commit, mode: "files", nodes: [], edges: [], total_files: 0, total_links: 0,
        max_connections: 0, truncated: false } });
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
      return route.fulfill({ json: [...saved.values()].slice(offset, offset + 25).map(({ id, title }) => summary(id, title)) });
    }
    if (!path.startsWith(chatsApi + "/")) return route.fulfill({ json: [] });

    const [chatId, action, target, command] = path.slice(chatsApi.length + 1).split("/");
    if (state.denied) return route.fulfill({ status: 403, json: { detail: "Repository access is no longer available." } });
    if (!action) {
      state.detailReads.push(chatId);
      const chat = saved.get(chatId);
      return chat ? route.fulfill({ json: chat }) : route.fulfill({ status: 404, json: { detail: "Chat unavailable." } });
    }
    if (request.method() === "POST" && action === "turns" && !target) {
      const body = request.postDataJSON() as Schema["ChatInput"];
      state.submissions.push({ chatId, ...body });
      const key = chatId + "/" + body.request_id;
      let submitted = requests.get(key);
      if (!submitted) {
        const chat = saved.get(chatId) ?? { ...summary(chatId, body.question), turns: [] };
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
  expect(navLabels[navLabels.indexOf("Code graph") + 1]).toBe("Repository chat");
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
  await expect(send(page)).toBeDisabled();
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

  await messages(page).getByRole("button", { name: /Review flow/ }).click();
  const graphDialog = page.getByRole("dialog", { name: "Review flow", exact: true });
  await expect(graphDialog.getByRole("region", { name: "Review flow diagram" })).toBeVisible();
  const graph = await download(page, graphDialog.getByRole("button", { name: "Download Mermaid" }));
  expect(graph).toEqual({ name: "review-flow.mmd", text: 'flowchart TD\n  n0["Queue"]\n  n1["Worker"]\n  n0 --> n1\n' });
  await graphDialog.getByRole("button", { name: "Close", exact: true }).click();

  await messages(page).getByRole("button", { name: /Recent reviews/ }).click();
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

  await citation.click();
  const code = page.getByRole("region", { name: "Indexed source" });
  await expect(code).toContainText("const review = new ReviewQueue();");
  await expect(code).toHaveAttribute("aria-description", "Source lines 42–42");
  await page.getByRole("button", { name: "First page" }).click();
  await expect(code).toContainText("import { ReviewQueue }");
  await page.goBack();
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
  const trigger = page.getByRole("combobox", { name: /^Create:/ });
  const search = page.getByRole("combobox", { name: "Find a mode" });
  const options = page.getByRole("listbox");
  await expect(trigger).toHaveAccessibleName("Create: Ask");
  await trigger.press("Enter");
  await expect(search).toBeFocused();
  await expect(options.getByRole("option")).toHaveText(["Ask", "Plan", "Chart", "Diagram", "Text file"]);
  if (process.env.REPOSITORY_CHAT_SCREENSHOTS) {
    await page.screenshot({ path: process.env.REPOSITORY_CHAT_SCREENSHOTS + "/code-mortis-chat-combobox-" + info.project.name + ".png" });
  }
  await search.fill("unknown");
  await expect(page.getByText("No modes found.")).toBeVisible();
  await search.press("Escape");
  await expect(options).toBeHidden();
  await expect(trigger).toBeFocused();
  await expect(trigger).toHaveAccessibleName("Create: Ask");

  await trigger.press("Enter");
  await search.fill("dia");
  await expect(options.getByRole("option")).toHaveText(["Diagram"]);
  await search.press("Enter");
  await expect(trigger).toHaveAccessibleName("Create: Diagram");
  await expect(trigger).toBeFocused();
  expect(server.submissions).toHaveLength(0);
  await trigger.press("Tab");
  await expect(page.getByRole("combobox", { name: /^Model:/ })).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("button", { name: /^Effort:/ })).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(send(page)).toBeFocused();
  await send(page).click();
  await expect(page.getByText(/Could not reach Code Mortis/)).toBeVisible();
  await expect(composer(page)).toHaveValue("Draw a review flowchart.");
  await send(page).click();
  await expect(cancel(page)).toBeVisible();
  expect(server.submissions).toHaveLength(2);
  expect(server.submissions[1]).toEqual(server.submissions[0]);
  expect(server.submissions[1].output).toBe("diagram");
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
  await page.getByRole("button", { name: "Effort: Medium" }).click();
  await page.getByRole("menuitemradio", { name: "High" }).click();
  await expect(page.getByRole("button", { name: "Effort: High" })).toBeVisible();
  await composer(page).fill("Explain the queue.");
  await send(page).click();
  await expect.poll(() => server.submissions.length).toBe(1);
  expect(server.submissions[0]).toMatchObject({ connection_id: "second", model: "deep-model", effort: "high" });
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
  await expect(page.getByRole("combobox", { name: "Create: Plan", exact: true })).toBeVisible();
  expect(server.submissions).toHaveLength(0);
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
    await page.getByRole("combobox", { name: "Create: Ask", exact: true }).click();
    await page.getByRole("option", { name: "Plan", exact: true }).click();
    await expect(page.getByRole("combobox", { name: "Create: Plan", exact: true })).toBeVisible();
    await send(page).click();
    await expect.poll(() => events.clients.has(turnId)).toBe(true);
    events.emit(turnId, "progress", { phase: "planning", text: "I found the worker and queue entry points." });
    await expect(page.getByText("I found the worker and queue entry points.")).toBeVisible();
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
    expect(server.submissions[1]).toMatchObject({ output: "plan", chatId: saved.id });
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
    await expect(page.getByRole("combobox", { name: "Create: Plan", exact: true })).toBeVisible();
    await composer(page).fill("Revise " + plan.filename + "\n\nMake the retry limit configurable.");
    await send(page).click();
    await expect.poll(() => server.submissions.length).toBe(3);
    expect(server.submissions[2].question).toBe("Revise " + plan.filename + "\n\nMake the retry limit configurable.");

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
