import { expect, test, type Page } from "@playwright/test";

const at = "2026-12-01T12:00:00Z";
const sha = "a".repeat(40);
const repository = { id: 22, installation_id: 10, full_name: "acme/payments", private: false, active: true, enabled: true,
  connection_id: "connection", connection_requires_setup: false, open_prs: 0, has_running_review: false, settings: {} };
const summary = { grade: "C", state: "current", coverage: "complete", freshness: "current", grade_scan_id: "scan", grade_sha: sha,
  graded_at: at, latest_scan_id: "scan", latest_status: "completed", latest_at: at, default_branch: "main", head_sha: sha, checked_at: at, counts: { high: 1 } };
type Finding = { id: string; state: string; version: number; title: string; path: string; severity: string; kind: string; scan_result: string | null };
const finding = (id: string, state: string): Finding => ({ id, state, version: 1, title: `Finding ${id}`, path: "src/orders.ts", severity: "high", kind: "code", scan_result: null });

async function mockSecurity(page: Page, options: { write?: boolean; openTotal?: number; acceptedTotal?: number } = {}) {
  const findings = [finding("a", "open"), finding("b", "accepted_risk"), finding("c", "resolved")];
  const patches: { id: string; body: { state: string; reason: string; version: number } }[] = [];
  const controls: { failPatch: boolean; hold: Promise<void> | null } = { failPatch: false, hold: null };
  const counts = () => Object.fromEntries(["open", "accepted_risk", "false_positive", "resolved"].map((state) => [state, findings.filter((item) => item.state === state).length]));
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace("/api/v1", "");
    let data: unknown = [];
    if (path === "/setup/status") data = { configured: true, public_url: url.origin };
    else if (path === "/auth/me") data = { id: 7, login: "developer", role: "admin", csrf: "csrf", avatar_url: "" };
    else if (path === "/repositories") data = [repository];
    else if (path === "/security/repositories/22") data = { repository, summary, can_write: options.write !== false,
      finding_count: findings.length, finding_state_counts: counts(), scan_count: 1 };
    else if (path === "/security/repositories/22/scans") data = { items: [], total: 0, page: 1, page_size: 10 };
    else if (path === "/security/repositories/22/findings") {
      const items = findings.filter((item) => item.state === url.searchParams.get("state"));
      const state = url.searchParams.get("state");
      const total = state === "open" && options.openTotal ? options.openTotal : state === "accepted_risk" && options.acceptedTotal ? options.acceptedTotal : items.length;
      data = { items, total, page: Number(url.searchParams.get("page") ?? 1), page_size: 10, registered_total: findings.length, state_counts: counts(),
        severity_counts: { high: findings.length }, kind_counts: { code: findings.length } };
    } else if (path.startsWith("/security/findings/") && request.method() === "PATCH") {
      if (controls.hold) await controls.hold;
      if (controls.failPatch) return route.fulfill({ status: 409, json: { detail: "The finding changed. Refresh it before updating its state." } });
      const id = path.split("/").at(-1)!;
      const body = request.postDataJSON();
      patches.push({ id, body });
      const item = findings.find((value) => value.id === id)!;
      Object.assign(item, { state: body.state, version: item.version + 1 });
      data = item;
    }
    await route.fulfill({ json: data });
  });
  return { patches, controls, findings };
}

const column = (page: Page, name: string) => page.getByRole("region", { name: "Findings board" }).getByRole("region", { name: new RegExp(`^${name}`) });
const card = (page: Page, id: string) => page.getByTestId("board-card").filter({ hasText: `Finding ${id}` });

test("security findings board folds the state tabs and keeps Resolved locked", async ({ page }) => {
  const { patches } = await mockSecurity(page, { openTotal: 25 });
  await page.goto("/security/repositories/22?tab=accepted_risk");
  const tabs = page.getByRole("tablist", { name: "Repository security" });
  await page.getByRole("group", { name: "Findings layout" }).getByRole("button", { name: "Board" }).click();
  await expect(tabs.getByRole("tab")).toHaveText([/^Findings/, /^Scan history/]);
  const board = page.getByRole("region", { name: "Findings board" });
  await expect(board.getByRole("heading")).toHaveText(["Open25", "Accepted risk1", "False positive0", "Resolved1"]);
  await expect(card(page, "c")).toHaveAttribute("draggable", "false");
  // The screen reader count covers every column, not only Open.
  await expect(page.getByRole("status").filter({ hasText: /findings$/ })).toHaveText("27 of 3 findings");
  // Board cards leave out the file path, and column pagination is compact.
  await expect(card(page, "a")).not.toContainText("src/orders.ts");
  const pages = column(page, "Open").getByRole("navigation", { name: "open findings pagination" });
  await expect(pages.getByRole("status")).toHaveText("Page 1 /  of 3");
  await expect(pages.getByRole("button", { name: "Next open findings" })).toBeEnabled();
  await expect(pages.getByRole("button", { name: "Previous open findings" })).toBeDisabled();

  await card(page, "a").dragTo(column(page, "Resolved"));
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await card(page, "c").dragTo(column(page, "Open"));
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(patches).toHaveLength(0);

  // The choice is kept for later security visits and does not change the PR pages.
  await page.goto("/security/repositories/22");
  await expect(board).toBeVisible();
  expect(await page.evaluate(() => [localStorage.getItem("findings-layout:security"), localStorage.getItem("findings-layout:pulls")])).toEqual(["board", null]);
});

test("security findings board asks for a reason, sends the version, and rolls back on conflict", async ({ page }) => {
  const { patches, controls } = await mockSecurity(page);
  await page.goto("/security/repositories/22?view=board");
  const dialog = page.getByRole("dialog", { name: "Mark as false positive?" });

  await card(page, "a").dragTo(column(page, "False positive"));
  await expect(dialog).toContainText("False positives do not affect the current grade");
  await expect(dialog.getByRole("button", { name: "Mark false positive" })).toBeDisabled();
  await dialog.getByRole("textbox", { name: "Reason" }).fill("Input is validated upstream.");
  let release = () => {};
  controls.hold = new Promise((resolve) => { release = resolve; });
  await dialog.getByRole("button", { name: "Mark false positive" }).click();
  // The open dialog hides the board from the accessibility tree, so select the column by id.
  await expect(page.locator("#board-false_positive + div").getByTestId("board-card")).toHaveAttribute("aria-busy", "true");
  release();
  controls.hold = null;
  await expect(dialog).toHaveCount(0);
  await expect(column(page, "False positive")).toContainText("Finding a");
  expect(patches.at(-1)).toEqual({ id: "a", body: { state: "false_positive", reason: "Input is validated upstream.", version: 1 } });

  controls.failPatch = true;
  await card(page, "b").dragTo(column(page, "Open"));
  const reopen = page.getByRole("dialog", { name: "Reopen finding?" });
  await reopen.getByRole("textbox", { name: "Reason" }).fill("The control was removed.");
  await reopen.getByRole("button", { name: "Reopen finding" }).click();
  await expect(reopen).toContainText("The finding changed. Refresh it before updating its state.");
  await reopen.getByRole("button", { name: "Cancel" }).click();
  await expect(column(page, "Accepted risk")).toContainText("Finding b");
  await expect(card(page, "b")).not.toHaveAttribute("aria-busy");
});

test("security findings board blocks drags for read-only users", async ({ page }) => {
  const { patches } = await mockSecurity(page, { write: false });
  await page.goto("/security/repositories/22?view=board");
  await expect(card(page, "a")).toHaveAttribute("draggable", "false");
  await card(page, "a").dragTo(column(page, "Accepted risk"));
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(patches).toHaveLength(0);
});

test("security findings board resets every column page when filters change", async ({ page }) => {
  await mockSecurity(page, { acceptedTotal: 25 });
  await page.goto("/security/repositories/22?view=board&accepted_risk_page=2");
  await expect(column(page, "Accepted risk").getByRole("navigation").getByRole("status")).toHaveText("Page 2 /  of 3");
  await page.getByRole("textbox", { name: "Search findings" }).fill("Finding");
  await page.getByRole("textbox", { name: "Search findings" }).press("Enter");
  await expect(page).toHaveURL(/search=Finding/);
  await expect(page).not.toHaveURL(/accepted_risk_page/);
});

test("security findings board saves once on a double submit and rechecks a row that changed in the dialog", async ({ page }) => {
  await page.clock.install();
  const { patches, controls, findings } = await mockSecurity(page);
  await page.goto("/security/repositories/22?view=board");
  const dialog = page.getByRole("dialog", { name: "Mark as false positive?" });

  await card(page, "a").dragTo(column(page, "False positive"));
  await dialog.getByRole("textbox", { name: "Reason" }).fill("Input is validated upstream.");
  let release = () => {};
  controls.hold = new Promise((resolve) => { release = resolve; });
  await dialog.getByRole("button", { name: "Mark false positive" }).dblclick();
  release();
  controls.hold = null;
  await expect(dialog).toHaveCount(0);
  expect(patches).toHaveLength(1);

  // Another user resolves the finding while the dialog is open; the refetched row blocks the move.
  await card(page, "b").dragTo(column(page, "Open"));
  const reopen = page.getByRole("dialog", { name: "Reopen finding?" });
  await reopen.getByRole("textbox", { name: "Reason" }).fill("The control was removed.");
  Object.assign(findings.find((item) => item.id === "b")!, { state: "resolved", version: 2 });
  await page.clock.fastForward(20_000);
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.locator("#board-resolved + div")).toContainText("Finding b");
  await reopen.getByRole("button", { name: "Reopen finding" }).click();
  await expect(reopen).toContainText("This finding changed. Close this dialog and try again.");
  expect(patches).toHaveLength(1);
});
