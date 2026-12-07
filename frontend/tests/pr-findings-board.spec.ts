import { expect, test, type Page } from "@playwright/test";

const repo = { id: 22, installation_id: 10, full_name: "acme/project", private: false, active: true, enabled: true, settings: {}, open_prs: 1 };
const pr = {
  id: "pr", repository_id: 22, number: 7, title: "Board view", author: "developer", url: "https://github.com/acme/project/pull/7",
  state: "open", head_ref: "feature", head_sha: "a".repeat(40), base_sha: "b".repeat(40), draft: false, fork: false,
  updated_at: "2026-12-01T12:00:00Z", open_findings: 1, latest_run: null,
};
type Finding = { id: string; status: string; content: string; path: string; start_line: number; end_line: number;
  severity: string; category: string; desired_status: string | null; sync_error: string | null };
const finding = (id: string, status: string, extra: Partial<Finding> = {}): Finding => ({ id, status, content: `Finding ${id}`, path: "src/app.ts",
  start_line: 3, end_line: 3, severity: "high", category: "bug", desired_status: null, sync_error: null, ...extra });

async function mockBoard(page: Page, options: { write?: boolean; findings?: Finding[]; resolvedTotal?: number } = {}) {
  const statuses: (string | null)[] = [];
  const patches: { id: string; body: { status: string; reason: string } }[] = [];
  const controls: { failPatch: boolean; hold: Promise<void> | null } = { failPatch: false, hold: null };
  const findings = options.findings ?? [finding("a", "open"), finding("b", "resolved")];
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace("/api/v1", "");
    const counts = () => Object.fromEntries(["open", "resolved", "dismissed"].map((status) => [status, findings.filter((item) => item.status === status).length]));
    let data: unknown = [];
    if (path === "/setup/status") data = { configured: true, public_url: url.origin };
    else if (path === "/auth/me") data = { id: 7, login: "developer", role: "admin", csrf: "csrf", avatar_url: "" };
    else if (path === "/repositories") data = [repo];
    else if (path === "/pulls/pr") data = { pull_request: pr, repository: repo, run_count: 1, has_active_run: false,
      latest_observed_run_id: null, finding_counts: counts(), can_write: options.write !== false };
    else if (path === "/pulls/pr/findings") {
      const status = url.searchParams.get("status");
      statuses.push(status);
      data = {
        groups: ["open", "resolved", "dismissed"].filter((group) => !status || group === status).map((group) => {
          const items = findings.filter((item) => item.status === group);
          const total = group === "resolved" && options.resolvedTotal ? options.resolvedTotal : items.length;
          const pageNumber = url.searchParams.get("group") === group ? Number(url.searchParams.get("page") ?? 1) : 1;
          return { group, items, total, page: pageNumber, has_more: pageNumber * 10 < total };
        }),
        total: findings.length, registered_total: findings.length, status_counts: counts(), category_counts: { bug: findings.length }, page_size: 10,
      };
    } else if (path.startsWith("/findings/") && request.method() === "PATCH") {
      if (controls.hold) await controls.hold;
      if (controls.failPatch) return route.fulfill({ status: 409, json: { detail: "This finding changed. Refresh and try again." } });
      const id = path.split("/").at(-1)!;
      const body = request.postDataJSON();
      patches.push({ id, body });
      const item = findings.find((value) => value.id === id)!;
      item.status = body.status;
      data = item;
    }
    await route.fulfill({ json: data });
  });
  return { statuses, patches, controls };
}

const column = (page: Page, name: string) => page.getByRole("region", { name: "Findings board" }).getByRole("region", { name: new RegExp(`^${name}`) });
const card = (page: Page, id: string) => page.getByTestId("board-card").filter({ hasText: `Finding ${id}` });

test("PR findings board shows every status as a column and folds the status tabs", async ({ page }) => {
  const { statuses } = await mockBoard(page);
  await page.goto("/pulls/pr?tab=resolved");
  const tabs = page.getByRole("tablist", { name: "Pull request views" });
  await expect(tabs.getByRole("tab", { name: /^Resolved/ })).toHaveAttribute("aria-selected", "true");
  const layout = page.getByRole("group", { name: "Findings layout" });
  await expect(layout.getByRole("button", { name: "List" })).toHaveAttribute("aria-pressed", "true");
  // Clicking the active layout keeps the current tab.
  await layout.getByRole("button", { name: "List" }).click();
  await expect(tabs.getByRole("tab", { name: /^Resolved/ })).toHaveAttribute("aria-selected", "true");

  await layout.getByRole("button", { name: "Board" }).click();
  await expect(page).toHaveURL(/view=board/);
  await expect(tabs.getByRole("tab")).toHaveText([/^Findings/, "Overview", "Changes", /^Run history/]);
  await expect(tabs.getByRole("tab", { name: /^Findings/ })).toHaveAttribute("aria-selected", "true");
  const board = page.getByRole("region", { name: "Findings board" });
  await expect(board.getByRole("heading")).toHaveText(["Open1", "Resolved1", "Dismissed0"]);
  await expect(column(page, "Resolved")).toContainText("Finding b");
  await expect(column(page, "Dismissed")).toContainText("None");
  expect(statuses.at(-1)).toBeNull();

  await board.getByRole("button", { name: /Finding a/ }).click();
  await expect(page.getByRole("dialog", { name: "Finding details" })).toBeVisible();
  await page.keyboard.press("Escape");

  await layout.getByRole("button", { name: "List" }).click();
  await expect(page).not.toHaveURL(/view=board/);
  await expect(tabs.getByRole("tab", { name: /^Resolved/ })).toBeVisible();
  await expect(page.getByRole("region", { name: "Findings board" })).toHaveCount(0);
  expect(statuses.at(-1)).toBe("open");

  // The layout choice is saved for later visits without a view parameter.
  await page.goto("/pulls/pr");
  await expect(page.getByRole("region", { name: "Findings board" })).toHaveCount(0);
  await layout.getByRole("button", { name: "Board" }).click();
  await page.goto("/pulls/pr");
  await expect(page.getByRole("region", { name: "Findings board" })).toBeVisible();
  await expect(layout.getByRole("button", { name: "Board" })).toHaveAttribute("aria-pressed", "true");
  expect(await page.evaluate(() => [localStorage.getItem("findings-layout:pulls"), localStorage.getItem("findings-layout:security")])).toEqual(["board", null]);
});

test("PR findings board moves cards with the finding panel's transitions", async ({ page }) => {
  const { patches, controls } = await mockBoard(page);
  await page.goto("/pulls/pr?view=board");
  await expect(card(page, "a")).toHaveAttribute("draggable", "true");

  // Resolved to Dismissed is not offered by the panel, so the drop is ignored.
  await card(page, "b").dragTo(column(page, "Dismissed"));
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(patches).toHaveLength(0);

  // While saving, the card already sits in its target column and pulses.
  let release = () => {};
  controls.hold = new Promise((resolve) => { release = resolve; });
  await card(page, "a").dragTo(column(page, "Resolved"));
  await expect(column(page, "Resolved").getByTestId("board-card").filter({ hasText: "Finding a" })).toHaveAttribute("aria-busy", "true");
  await expect(column(page, "Resolved").getByRole("heading")).toHaveText("Resolved2");
  release();
  controls.hold = null;
  await expect(card(page, "a")).not.toHaveAttribute("aria-busy");
  await expect(column(page, "Resolved")).toContainText("Finding a");
  expect(patches.at(-1)).toEqual({ id: "a", body: { status: "resolved", reason: "" } });

  // A failed move returns the card and shows the error.
  controls.failPatch = true;
  await card(page, "b").dragTo(column(page, "Open"));
  await expect(page.getByText("This finding changed. Refresh and try again.")).toBeVisible();
  await expect(column(page, "Resolved")).toContainText("Finding b");
  await expect(card(page, "b")).not.toHaveAttribute("aria-busy");
  controls.failPatch = false;

  await card(page, "b").dragTo(column(page, "Open"));
  await expect(column(page, "Open")).toContainText("Finding b");
  expect(patches.at(-1)).toEqual({ id: "b", body: { status: "open", reason: "" } });

  // Dismissal asks for the reason the API requires; cancelling sends nothing.
  await card(page, "b").dragTo(column(page, "Dismissed"));
  const dialog = page.getByRole("dialog", { name: "Dismiss finding?" });
  await expect(dialog).toBeVisible();
  await expect(dialog.getByRole("button", { name: "Confirm dismissal" })).toBeDisabled();
  await dialog.getByRole("button", { name: "Cancel" }).click();
  await expect(dialog).toHaveCount(0);
  expect(patches).toHaveLength(2);

  await card(page, "b").dragTo(column(page, "Dismissed"));
  await dialog.getByRole("textbox", { name: "Why dismiss this finding?" }).fill("Covered by an integration test.");
  controls.failPatch = true;
  await dialog.getByRole("button", { name: "Confirm dismissal" }).click();
  await expect(dialog).toContainText("This finding changed. Refresh and try again.");
  controls.failPatch = false;
  await dialog.getByRole("button", { name: "Confirm dismissal" }).click();
  await expect(dialog).toHaveCount(0);
  await expect(column(page, "Dismissed")).toContainText("Finding b");
  expect(patches.at(-1)).toEqual({ id: "b", body: { status: "dismissed", reason: "Covered by an integration test." } });
});

test("PR findings board blocks drags for read-only users and pending GitHub syncs", async ({ page }) => {
  await mockBoard(page, { findings: [finding("a", "open", { desired_status: "resolved" }), finding("b", "open")] });
  await page.goto("/pulls/pr?view=board");
  // A GitHub-pending change pulses in its target column without a text label.
  await expect(column(page, "Resolved").getByTestId("board-card")).toHaveAttribute("aria-busy", "true");
  await expect(column(page, "Resolved").getByTestId("board-card")).toHaveText(/^Finding a/);
  await expect(column(page, "Open").getByRole("heading")).toHaveText("Open1");
  await expect(card(page, "a")).toHaveAttribute("draggable", "false");
  await expect(card(page, "b")).toHaveAttribute("draggable", "true");

  await page.unrouteAll();
  const { patches } = await mockBoard(page, { write: false });
  await page.reload();
  await expect(card(page, "a")).toHaveAttribute("draggable", "false");
  await card(page, "a").dragTo(column(page, "Resolved"));
  await expect(column(page, "Open")).toContainText("Finding a");
  expect(patches).toHaveLength(0);
});

test("PR findings board resets every column page when filters change", async ({ page }) => {
  await mockBoard(page, { resolvedTotal: 25 });
  await page.goto("/pulls/pr?view=board&resolved_page=2");
  await expect(column(page, "Resolved").getByRole("navigation").getByRole("status")).toHaveText("Page 2 /  of 3");
  await page.getByRole("textbox", { name: "Search findings" }).fill("Finding");
  await page.getByRole("textbox", { name: "Search findings" }).press("Enter");
  await expect(page).toHaveURL(/q=Finding/);
  await expect(page).not.toHaveURL(/resolved_page/);
});
