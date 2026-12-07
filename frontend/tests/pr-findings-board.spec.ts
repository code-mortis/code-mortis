import { expect, test, type Page } from "@playwright/test";

const repo = { id: 22, installation_id: 10, full_name: "acme/project", private: false, active: true, enabled: true, settings: {}, open_prs: 1 };
const pr = {
  id: "pr", repository_id: 22, number: 7, title: "Board view", author: "developer", url: "https://github.com/acme/project/pull/7",
  state: "open", head_ref: "feature", head_sha: "a".repeat(40), base_sha: "b".repeat(40), draft: false, fork: false,
  updated_at: "2026-12-01T12:00:00Z", open_findings: 1, latest_run: null,
};
const finding = (id: string, status: string) => ({ id, status, content: `Finding ${id}`, path: "src/app.ts", start_line: 3, end_line: 3,
  severity: "high", category: "bug", desired_status: null, sync_error: null });

async function mockBoard(page: Page) {
  const statuses: (string | null)[] = [];
  await page.route("**/api/v1/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace("/api/v1", "");
    let data: unknown = [];
    if (path === "/setup/status") data = { configured: true, public_url: url.origin };
    else if (path === "/auth/me") data = { id: 7, login: "developer", role: "admin", csrf: "csrf", avatar_url: "" };
    else if (path === "/repositories") data = [repo];
    else if (path === "/pulls/pr") data = { pull_request: pr, repository: repo, run_count: 1, has_active_run: false,
      latest_observed_run_id: null, finding_counts: { open: 1, resolved: 1, dismissed: 0 }, can_write: true };
    else if (path === "/pulls/pr/findings") {
      const status = url.searchParams.get("status");
      statuses.push(status);
      const groups = [["open", finding("a", "open")], ["resolved", finding("b", "resolved")], ["dismissed", null]] as const;
      data = {
        groups: groups.filter(([group]) => !status || group === status)
          .map(([group, item]) => ({ group, items: item ? [item] : [], total: item ? 1 : 0, page: 1, has_more: false })),
        total: 2, registered_total: 2, status_counts: { open: 1, resolved: 1, dismissed: 0 }, category_counts: { bug: 2 }, page_size: 10,
      };
    }
    await route.fulfill({ json: data });
  });
  return statuses;
}

test("PR findings board shows every status as a column and folds the status tabs", async ({ page }) => {
  const statuses = await mockBoard(page);
  await page.goto("/pulls/pr?tab=resolved");
  const tabs = page.getByRole("tablist", { name: "Pull request views" });
  await expect(tabs.getByRole("tab", { name: /^Resolved/ })).toHaveAttribute("aria-selected", "true");
  const layout = page.getByRole("group", { name: "Findings layout" });
  await expect(layout.getByRole("button", { name: "List" })).toHaveAttribute("aria-pressed", "true");

  await layout.getByRole("button", { name: "Board" }).click();
  await expect(page).toHaveURL(/view=board/);
  await expect(tabs.getByRole("tab")).toHaveText([/^Findings/, "Overview", "Changes", /^Run history/]);
  await expect(tabs.getByRole("tab", { name: /^Findings/ })).toHaveAttribute("aria-selected", "true");
  const board = page.getByRole("region", { name: "Findings board" });
  await expect(board.getByRole("heading")).toHaveText(["Open1", "Resolved1", "Dismissed0"]);
  await expect(board.getByRole("region", { name: /^Resolved/ })).toContainText("Finding b");
  await expect(board.getByRole("region", { name: /^Dismissed/ })).toContainText("None");
  expect(statuses.at(-1)).toBeNull();

  await board.getByRole("button", { name: /Finding a/ }).click();
  await expect(page.getByRole("dialog", { name: "Finding details" })).toBeVisible();
  await page.keyboard.press("Escape");

  await layout.getByRole("button", { name: "List" }).click();
  await expect(page).not.toHaveURL(/view=board/);
  await expect(tabs.getByRole("tab", { name: /^Resolved/ })).toBeVisible();
  await expect(page.getByRole("region", { name: "Findings board" })).toHaveCount(0);
  expect(statuses.at(-1)).toBe("open");
});
