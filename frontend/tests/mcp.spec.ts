import { test, expect, type Locator, type Page } from "@playwright/test";

// Icon buttons label themselves with a tooltip; focus opens it without a pointer.
async function expectTooltip(target: Locator, text: string) {
  // A close still pending from a click, scroll or focus return can land after the focus; focus again until it stays.
  await expect(async () => {
    await target.blur();
    await target.focus();
    await expect(target.page().getByRole("tooltip")).toHaveText(text, { timeout: 1000 });
  }).toPass();
}

const at = "2026-10-05T13:20:00Z";

const repositories = [
  { id: 22, full_name: "acme/payments", open_prs: 2, enabled: true, active: true },
  { id: 23, full_name: "acme/billing", open_prs: 0, enabled: true, active: true },
];

const settings = {
  enabled: true,
  reviews_enabled: true,
  security_enabled: false,
  code_enabled: false,
  management_enabled: false,
  allowed_client_domains: ["agent.example.com"],
  public_url: "https://reviews.example.com",
  can_manage: true,
};

const clients = [
  { client_id: "my-agent", client_name: "My agent", redirect_uris: ["https://agent.example.com/callback"] },
];

const grants = [
  {
    id: "grant-1", client_id: "my-agent", client_name: "My agent", domain: "unified",
    scopes: ["reviews:read", "reviews:run"], repository_ids: [], repository_ids_by_group: { reviews: [22] },
    created_at: at, expires_at: "2099-11-04T13:20:00Z", last_used_at: at, revoked_at: null,
  },
];

const authorizePreview = {
  request_id: "req-1",
  client_name: "My agent",
  client_id: "my-agent",
  redirect_uri: "https://agent.example.com/callback",
  domain: "unified",
  scopes: [
    { name: "reviews:read", group: "reviews", label: "Read reviews", description: "List repositories, runs, findings and coverage." },
    { name: "reviews:run", group: "reviews", label: "Run reviews", description: "Start, resume or stop reviews with the selected connection." },
  ],
  repositories_by_group: { reviews: repositories },
  expires_at: "2026-10-05T13:30:00Z",
};

const approvalDetail = {
  id: "approval-1",
  tool: "security_create_issue",
  domain: "security",
  summary: "Create a GitHub issue for finding finding-9 in acme/payments.",
  arguments: { repository_id: 22, finding_id: "finding-9", title: "Fix exposed secret", visibility: "public" },
  expires_at: "2026-10-05T14:20:00Z",
  approved_at: null,
  consumed_at: null,
};

type Writes = { method: string; path: string; body: unknown }[];

async function mockMcp(page: Page, options: {
  role?: string;
  failFirstSettings?: boolean;
  empty?: boolean;
  settingsOverride?: Record<string, unknown>;
  codeConsent?: boolean;
} = {}) {
  const writes: Writes = [];
  let currentClients = options.empty ? [] : structuredClone(clients);
  type Grant = {
    id: string; client_id: string; client_name: string; domain: string; scopes: string[];
    repository_ids: number[]; repository_ids_by_group?: Record<string, number[]>; created_at: string; expires_at: string; last_used_at: string | null; revoked_at: string | null;
  };
  let currentGrants: Grant[] = options.empty ? [] : structuredClone(grants);
  let currentSettings = { ...settings, ...(options.settingsOverride ?? {}) };
  let settingsCalls = 0;
  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace("/api/v1", "");
    const method = request.method();
    if (method !== "GET") writes.push({ method, path, body: request.postDataJSON() });
    if (path === "/setup/status") return route.fulfill({ json: { configured: true, public_url: "https://reviews.example.com" } });
    if (path === "/auth/me") return route.fulfill({ json: { id: 7, login: "carlos", role: options.role ?? "admin", avatar_url: "", csrf: "csrf-from-session" } });
    if (path === "/repositories") return route.fulfill({ json: repositories });
    if (path === "/settings") return route.fulfill({ json: { github_app: { id: "1", slug: "app", install_url: "https://github.com" }, installations: [], members: [], failed_jobs: [], public_url: "https://reviews.example.com" } });
    if (path === "/connections") return route.fulfill({ json: method === "GET" ? [] : {} });
    if (path === "/providers") return route.fulfill({ json: [] });
    if (path === "/mcp/settings") {
      if (method === "GET") {
        settingsCalls += 1;
        if (options.failFirstSettings && settingsCalls === 1) return route.fulfill({ status: 503, json: { detail: "MCP unavailable." } });
        return route.fulfill({ json: currentSettings });
      }
      currentSettings = { ...currentSettings, ...(request.postDataJSON() as object) };
      return route.fulfill({ json: currentSettings });
    }
    if (path === "/mcp/clients") {
      if (method === "GET") return route.fulfill({ json: currentClients });
      const body = request.postDataJSON() as { client_id: string; client_name: string; redirect_uris: string[] };
      currentClients = [...currentClients, body];
      return route.fulfill({ json: body });
    }
    if (path.startsWith("/mcp/clients/")) {
      const id = decodeURIComponent(path.split("/").at(-1)!);
      currentClients = currentClients.filter((c) => c.client_id !== id);
      currentGrants = currentGrants.filter((g) => g.client_id !== id);
      return route.fulfill({ json: { ok: true } });
    }
    if (path === "/mcp/grants") return route.fulfill({ json: currentGrants });
    if (path.startsWith("/mcp/grants/")) {
      const id = decodeURIComponent(path.split("/").at(-1)!);
      currentGrants = currentGrants.map((g) => (g.id === id ? { ...g, revoked_at: at } : g));
      return route.fulfill({ json: { ok: true } });
    }
    if (path === "/mcp/authorize" && method === "GET") {
      if (url.searchParams.get("request_id") !== "req-1") return route.fulfill({ status: 404, json: { detail: "Authorization request expired. Return to the agent and start again." } });
      return route.fulfill({ json: options.codeConsent ? { ...authorizePreview, repositories_by_group: { code: repositories }, scopes: [
        { name: "code:read", group: "code", label: "Read code", description: "Read indexed definitions, file dependencies and source at exact commits in selected repositories. No indexing, model runs or writes." },
      ] } : authorizePreview });
    }
    if (path === "/mcp/authorize") {
      const body = request.postDataJSON() as { approve: boolean };
      return route.fulfill({ json: { redirect_url: body.approve ? "/settings?tab=mcp&authorized=1" : "/settings?tab=mcp&denied=1" } });
    }
    if (path === "/mcp/approvals/approval-1" && method === "GET") return route.fulfill({ json: approvalDetail });
    if (path === "/mcp/approvals/approval-1") {
      const body = request.postDataJSON() as { approve: boolean };
      return route.fulfill({ json: { approved: body.approve } });
    }
    return route.fulfill({ status: 404, json: { detail: `Unexpected test request: ${path}` } });
  });
  return writes;
}

async function noOverflow(page: Page) {
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
}

async function openGrant(page: Page, client: string, domain: string) {
  await page.getByRole("button", { name: `View ${client} ${domain} grant`, exact: true }).click();
  const dialog = page.getByRole("dialog", { name: client, exact: true });
  await expect(dialog).toBeVisible();
  return dialog;
}

test("admin toggles groups, registers a client, and revokes a grant", async ({ page }, info) => {
  const writes = await mockMcp(page);
  await page.goto("/settings?tab=mcp");
  await expect(page.getByRole("heading", { name: "MCP access", exact: true })).toBeVisible();
  await expect(page.getByLabel("Security", { exact: true })).not.toBeChecked();
  await expect(page.getByLabel("Reviews", { exact: true })).toBeChecked();
  await expect(page.getByLabel("Code", { exact: true })).not.toBeChecked();
  await expect(page.getByRole("form", { name: "Register a client manually" })).not.toBeVisible();
  await expect(page.getByLabel("MCP endpoint", { exact: true })).toHaveCount(0);
  await expect(page.getByLabel("Allow management through MCP", { exact: true })).toBeVisible();
  await expect(page.getByLabel("Allowed client domains")).toBeVisible();
  await expect(page.locator("summary").filter({ hasText: "Advanced settings" })).toHaveCount(0);
  const registration = page.locator("summary").filter({ hasText: "Registered clients" });
  const connected = page.getByRole("heading", { name: "Connected grants", exact: true });
  const typography = (element: Element) => {
    const css = getComputedStyle(element);
    return [css.fontFamily, css.fontSize, css.fontWeight, css.color];
  };
  expect(await registration.evaluate(typography)).toEqual(await connected.evaluate(typography));
  expect((await registration.boundingBox())!.y).toBeGreaterThan((await connected.boundingBox())!.y);

  await page.getByLabel("Security", { exact: true }).click();
  await page.getByLabel("Code", { exact: true }).click();
  await expect(page.getByLabel("Enable MCP")).toBeChecked();
  await page.getByLabel("Allowed client domains").fill("agent.example.com\npartner.example.org");
  await page.getByRole("button", { name: "Save MCP settings", exact: true }).click();
  await expect(page.getByText("MCP settings saved.")).toBeVisible();
  expect(writes.find((w) => w.path === "/mcp/settings" && w.method === "PUT")?.body).toMatchObject({
    enabled: true, reviews_enabled: true, security_enabled: true, code_enabled: true, allowed_client_domains: ["agent.example.com", "partner.example.org"],
  });

  const details = await openGrant(page, "My agent", "unified");
  await expect(details.getByText("my-agent", { exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  await page.locator("summary").filter({ hasText: "Registered clients" }).click();
  await expect(page.getByRole("form", { name: "Register a client manually" })).toBeVisible();
  await expect(page.getByText("Includes clients registered automatically", { exact: false })).toBeVisible();
  await expect(page.getByRole("heading", { name: "Register a client manually", exact: true })).toBeVisible();
  await page.getByLabel("Client ID").fill("second-agent");
  await page.getByLabel("Display name").fill("Second agent");
  await page.getByLabel(/Redirect URIs/).fill("https://second.example.com/callback");
  await page.getByRole("button", { name: "Register client", exact: true }).click();
  await expect(page.getByText("Client registered.")).toBeVisible();
  await expect(page.getByText("second-agent", { exact: true })).toBeVisible();
  expect(writes.find((w) => w.path === "/mcp/clients" && w.method === "POST")?.body).toMatchObject({ client_id: "second-agent" });
  await page.getByRole("button", { name: "Remove Second agent", exact: true }).click();
  const removal = page.getByRole("dialog", { name: "Remove Second agent?" });
  await removal.getByRole("button", { name: "Cancel", exact: true }).click();
  await expect(page.getByRole("button", { name: "Remove Second agent", exact: true })).toBeFocused();
  expect(writes.some((w) => w.path === "/mcp/clients/second-agent")).toBe(false);
  await page.getByRole("button", { name: "Remove Second agent", exact: true }).click();
  await removal.getByRole("button", { name: "Remove client", exact: true }).click();
  await expect(page.getByText("Client removed. Its grants were revoked.")).toBeVisible();
  await expect(page.getByText("second-agent", { exact: true })).toHaveCount(0);
  await expect(page.locator("summary").filter({ hasText: "Registered clients" })).toBeFocused();
  expect(writes.some((w) => w.path === "/mcp/clients/second-agent" && w.method === "DELETE")).toBe(true);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: `/private/tmp/mcp-registered-clients-${info.project.name}.png`, fullPage: true });
  await page.locator("summary").filter({ hasText: "Registered clients" }).click();
  await expect(page.getByRole("form", { name: "Register a client manually" })).not.toBeVisible();

  await openGrant(page, "My agent", "unified");
  await details.getByRole("button", { name: "Revoke", exact: true }).click();
  await expect(page.getByText("Grant revoked.")).toBeVisible();
  await expect(page.getByRole("heading", { name: "Connected grants", exact: true })).toBeFocused();
  await expect(page.getByRole("heading", { name: "No connected agents", exact: true })).toBeVisible();
  await expect(page.getByRole("article", { name: "My agent unified grant" })).toHaveCount(0);
  await page.locator("summary").filter({ hasText: "Revoked grants" }).click();
  await expect(page.getByRole("article", { name: "My agent unified grant" }).getByText("Revoked")).toBeVisible();
  expect(writes.some((w) => w.path === "/mcp/grants/grant-1" && w.method === "DELETE")).toBe(true);

  if (info.project.name === "desktop") {
    await page.getByRole("button", { name: "Switch to dark mode" }).click();
    await expect(page.locator("html")).toHaveClass(/dark/);
  }
  await noOverflow(page);
  await page.evaluate(() => window.scrollTo(0, 0));
  await page.screenshot({ path: `/private/tmp/mcp-settings-viewport-${info.project.name}.png` });
  await page.screenshot({ path: `/private/tmp/mcp-settings-${info.project.name}.png`, fullPage: true });
});

test("the master switch disables every group through one save", async ({ page }) => {
  const writes = await mockMcp(page);
  await page.goto("/settings?tab=mcp");
  await page.getByRole("switch", { name: "Enable MCP", exact: true }).click();
  await page.getByRole("button", { name: "Save MCP settings", exact: true }).click();
  await expect(page.getByText("MCP settings saved.")).toBeVisible();
  expect(writes).toEqual([{
    method: "PUT", path: "/mcp/settings", body: { ...Object.fromEntries(
      Object.entries(settings).filter(([key]) => key !== "public_url" && key !== "can_manage"),
    ), enabled: false },
  }]);
  await expect(page.getByRole("switch", { name: "Enable MCP", exact: true })).not.toBeChecked();
  await page.getByRole("button", { name: "MCP installation instructions", exact: true }).click();
  await expect(page.getByText("MCP is off.", { exact: false })).toBeVisible();
});

test("member sees instance status and grants without admin switches", async ({ page }, info) => {
  await mockMcp(page, { role: "member", settingsOverride: { can_manage: false } });
  await page.goto("/settings?tab=mcp");
  await expect(page.getByRole("heading", { name: "MCP access", exact: true })).toBeVisible();
  await expect(page.getByText("Available tool groups are Reviews.")).toBeVisible();
  await expect(page.getByLabel("Enable MCP")).toHaveCount(0);
  await expect(page.getByLabel("Reviews", { exact: true })).toHaveCount(0);
  await expect(page.getByText("Registered clients")).toHaveCount(0);
  await expect(page.getByLabel("MCP endpoint", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "MCP installation instructions", exact: true })).toHaveCount(1);
  await expect(page.locator("summary").filter({ hasText: "Advanced settings" })).toHaveCount(0);
  await expect(page.getByRole("article", { name: "My agent unified grant" })).toContainText("1 repository");
  await expect(page.getByRole("navigation", { name: "Breadcrumb", exact: true }).locator('[aria-current="page"]')).toHaveText("MCP access");
  if (info.project.name === "mobile") {
    await page.evaluate(() => localStorage.setItem("theme", "dark"));
    await page.reload();
    await expect(page.getByRole("heading", { name: "MCP access", exact: true })).toBeVisible();
    await expect(page.locator("html")).toHaveClass(/dark/);
  }
  await noOverflow(page);
  await page.screenshot({ path: `/private/tmp/mcp-settings-member-${info.project.name}.png`, fullPage: true });
});

test("members see MCP as off even with groups configured", async ({ page }) => {
  await mockMcp(page, { role: "member", settingsOverride: { enabled: false, can_manage: false } });
  await page.goto("/settings?tab=mcp");
  await expect(page.getByText("MCP is off. An administrator can enable it.")).toBeVisible();
  await expect(page.getByText("Available tool groups", { exact: false })).toHaveCount(0);
  await expect(page.getByRole("switch", { name: "Enable MCP" })).toHaveCount(0);
  await page.getByRole("button", { name: "MCP installation instructions", exact: true }).click();
  await expect(page.getByRole("dialog").getByText("An administrator must enable it", { exact: false })).toBeVisible();
});

test("settings errors offer retry and empty grants stay readable", async ({ page }) => {
  await mockMcp(page, { failFirstSettings: true, empty: true });
  await page.goto("/settings?tab=mcp");
  await expect(page.getByRole("alert").first()).toBeVisible();
  await page.getByRole("button", { name: "Retry MCP settings", exact: true }).click();
  await expect(page.getByLabel("Reviews", { exact: true })).toBeVisible();
  await page.locator("summary").filter({ hasText: "Registered clients" }).click();
  await expect(page.getByText("No registered clients.", { exact: false })).toBeVisible();
  await expect(page.getByRole("heading", { name: "No connected agents", exact: true })).toBeVisible();
  await expect(page.locator("summary").filter({ hasText: "Revoked grants" })).toHaveCount(0);
});

test("compact grants open full access details at narrow widths", async ({ page }, info) => {
  const writes = await mockMcp(page, { role: "member", settingsOverride: { can_manage: false } });
  const clientId = "8d8a5622-831d-42de-b25d-6618b6faede7";
  const repositoryName = `acme/${"long-repository-name-".repeat(4)}service`;
  const longClientName = `Agent${"WithALongName".repeat(8)}`;
  await page.route("**/api/v1/repositories", (route) => route.fulfill({ json: [
    repositories[0], { ...repositories[1], full_name: repositoryName },
  ] }));
  await page.route("**/api/v1/mcp/grants", (route) => route.fulfill({ json: [
    { ...grants[0], client_id: clientId, client_name: "Codex", scopes: ["reviews:read", "reviews:run", "reviews:write", "security:read"], repository_ids_by_group: { reviews: [22], security: [23] } },
    { ...grants[0], id: "grant-2", client_name: "Codex", domain: "security", revoked_at: at,
      scopes: ["security:issues", "security:read", "security:run", "security:write"], repository_ids: [22, 23, 999] },
    { ...grants[0], id: "grant-3", client_name: longClientName, domain: "reviews", last_used_at: null, scopes: [], repository_ids: [] },
  ] }));
  await page.goto("/settings?tab=mcp");
  const connected = page.getByRole("region", { name: "Connected grants" });
  const active = connected.getByRole("article", { name: "Codex unified grant", exact: true });
  const revoked = connected.getByRole("article", { name: "Codex security grant", exact: true });
  await expect(active).not.toContainText(clientId);
  await expect(active).not.toContainText("reviews:read");
  await expect(active).toContainText("2 repositories");
  await expect(active).toContainText("Expires");
  const trigger = active.getByRole("button");
  await trigger.focus();
  await page.keyboard.press("Enter");
  const details = page.getByRole("dialog", { name: "Codex", exact: true });
  await expect(details.getByText(clientId, { exact: true })).toBeVisible();
  await expect(details).toContainText("reviews:read");
  await expect(details).toContainText("reviews:run");
  await expect(details).toContainText("reviews:write");
  await expect(details.getByText("Reviews", { exact: true }).locator("..")).toContainText("acme/payments");
  await expect(details.getByText("Security", { exact: true }).locator("..")).toContainText(repositoryName);
  await expect(details).toContainText("Granted");
  await expect(details).toContainText("Last used");
  await expect(details.getByRole("button", { name: "Revoke", exact: true })).toBeEnabled();
  await page.keyboard.press("Escape");
  await expect(trigger).toBeFocused();
  await expect(connected.getByRole("heading", { level: 4 })).toHaveText(["Codex", longClientName]);
  await expect(revoked).toHaveCount(0);
  const history = connected.locator("summary").filter({ hasText: "Revoked grants" });
  await expect(history).toHaveText("Revoked grants 1");
  await history.focus();
  await page.keyboard.press("Enter");
  await expect(revoked.getByText("Revoked", { exact: true })).toBeVisible();
  const revokedDetails = await openGrant(page, "Codex", "security");
  await expect(revokedDetails).toContainText(repositoryName);
  await expect(revokedDetails).toContainText("#999");
  await expect(revokedDetails.getByRole("button", { name: "Revoke" })).toHaveCount(0);
  await page.keyboard.press("Escape");
  const emptyDetails = await openGrant(page, longClientName, "reviews");
  await expect(emptyDetails.getByText("Never used", { exact: true })).toBeVisible();
  await expect(emptyDetails.getByText("None selected", { exact: true })).toBeVisible();
  await page.keyboard.press("Escape");

  for (const theme of ["light", "dark"]) {
    await page.evaluate((value) => localStorage.setItem("theme", value), theme);
    await page.reload();
    await expect(connected.getByRole("article")).toHaveCount(2);
    for (const width of info.project.name === "desktop" ? [1277, 1024, 768] : [390, 320]) {
      await page.setViewportSize({ width, height: 905 });
      await noOverflow(page);
      expect(await connected.getByRole("article").evaluateAll((articles) => articles.every((article) => {
        const bounds = article.getBoundingClientRect();
        return [...article.querySelectorAll("h4, dd, p, button")].every((element) => {
          const rect = element.getBoundingClientRect();
          return rect.left >= bounds.left && rect.right <= bounds.right && element.scrollWidth <= element.clientWidth + 1;
        });
      }))).toBe(true);
      await page.evaluate(() => window.scrollTo(0, 0));
      await page.screenshot({ path: `/private/tmp/mcp-grants-${width}-${theme}.png`, fullPage: true });
    }
    await history.click();
    await expect(connected.getByRole("article")).toHaveCount(3);
    await noOverflow(page);
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({ path: `/private/tmp/mcp-grants-history-${info.project.name}-${theme}.png`, fullPage: true });
    const modal = await openGrant(page, "Codex", "security");
    await noOverflow(page);
    expect(await modal.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
    await page.screenshot({ path: `/private/tmp/mcp-grant-details-${info.project.name}-${theme}.png` });
    await page.keyboard.press("Escape");
  }
  expect(writes).toEqual([]);
});

test("the setup prompt starts one Codex login with server-discovered permissions", async ({ page }, info) => {
  const origin = "https://code-mortis.my-company.example";
  const writes = await mockMcp(page, { settingsOverride: { public_url: `${origin}/` } });
  await page.goto("/settings?tab=mcp");
  const endpoint = `${origin}/mcp`;
  await expect(page.getByLabel("MCP endpoint", { exact: true })).toHaveCount(0);
  await page.evaluate(() => Object.defineProperty(navigator, "clipboard", { value: {
    writeText: async (value: string) => { document.body.dataset.copiedMcp = value; },
  } }));
  if (info.project.name === "desktop") {
    await page.getByRole("button", { name: "Switch to dark mode" }).click();
    await expect(page.locator("html")).toHaveClass(/dark/);
  }

  const button = page.getByRole("button", { name: "MCP installation instructions", exact: true });
  await expect(button).toHaveAttribute("aria-expanded", "false");
  await expect(button).toHaveAttribute("data-variant", "link");
  await expect(button).toHaveCSS("border-width", "0px");
  await button.focus();
  await page.keyboard.press("Enter");
  const dialog = page.getByRole("dialog", { name: "MCP installation instructions", exact: true });
  await expect(dialog).toBeVisible();
  expect(await dialog.evaluate((element) => element.scrollWidth <= element.clientWidth)).toBe(true);
  await expect(dialog.getByLabel("MCP endpoint", { exact: true })).toHaveText(endpoint);
  await expect(dialog.getByLabel("MCP endpoint", { exact: true })).toHaveCSS("border-width", "0px");
  await dialog.getByRole("button", { name: "Copy MCP endpoint", exact: true }).click();
  await expect(page.locator("body")).toHaveAttribute("data-copied-mcp", endpoint);
  await expectTooltip(dialog.getByRole("button", { name: "Copy MCP endpoint", exact: true }), "Copied");
  const text = page.getByRole("textbox", { name: "MCP installation prompt text", exact: true });
  const prompt = await text.inputValue();
  expect(prompt).toContain(`Server URL: ${endpoint}`);
  expect(prompt).toContain(`claude mcp add --transport http codemortis '${endpoint}'`);
  expect(prompt).toContain(`[mcp_servers.codemortis]\nurl = "${endpoint}"\noauth_resource = "${endpoint}"`);
  expect(prompt.match(/^codex mcp .*$/gm)).toEqual(["codex mcp login codemortis --oauth-client-registration dcr"]);
  expect(prompt).not.toMatch(/^scopes\s*=|--scopes/m);
  const copyPrompt = dialog.getByRole("button", { name: "Copy MCP installation prompt", exact: true });
  await expect(copyPrompt).toHaveAttribute("data-variant", "ghost");
  if (info.project.name === "desktop") {
    await page.mouse.move(0, 0);
    await expect(copyPrompt).toHaveCSS("opacity", "0");
    await text.hover();
  }
  await expect(copyPrompt).toHaveCSS("opacity", "1");
  await copyPrompt.click();
  await expect(page.locator("body")).toHaveAttribute("data-copied-mcp", prompt);
  await expect(page.getByRole("status")).toContainText("MCP installation prompt copied.");
  expect(writes).toHaveLength(0);
  await text.scrollIntoViewIfNeeded();
  await noOverflow(page);
  await page.screenshot({ path: `/private/tmp/mcp-install-unified-${info.project.name}.png` });
  await page.keyboard.press("Escape");
  await expect(dialog).toHaveCount(0);
  await expect(button).toBeFocused();
  await expect(text).toHaveCount(0);
});

test("copy failure keeps the endpoint and prompt available for manual copying", async ({ page }) => {
  await mockMcp(page, { role: "member", settingsOverride: { can_manage: false } });
  await page.goto("/settings?tab=mcp");
  await page.evaluate(() => Object.defineProperty(navigator, "clipboard", { value: {
    writeText: async () => { throw new Error("Clipboard denied"); },
  } }));
  await page.getByRole("button", { name: "MCP installation instructions", exact: true }).click();
  await page.getByRole("button", { name: "Copy MCP endpoint", exact: true }).click();
  await expect(page.getByRole("alert")).toHaveText("Could not copy. Select the endpoint and copy it manually.");
  await expect(page.getByLabel("MCP endpoint", { exact: true })).toHaveText("https://reviews.example.com/mcp");
  await page.getByRole("textbox", { name: "MCP installation prompt text", exact: true }).hover();
  await page.getByRole("button", { name: "Copy MCP installation prompt", exact: true }).click();
  await expect(page.getByRole("alert")).toHaveText("Could not copy. Select the prompt and copy it manually.");
  await expect(page.getByRole("textbox", { name: "MCP installation prompt text", exact: true })).toBeVisible();
  await noOverflow(page);
});

test("consent selects a subset, approves, and denies exact scopes", async ({ page }, info) => {
  const writes = await mockMcp(page);
  await page.goto("/mcp/authorize?request_id=req-1");
  await expect(page.getByRole("heading", { name: "Authorize this agent?", exact: true })).toBeVisible();
  await expect(page.getByText("https://agent.example.com/callback")).toBeVisible();
  await expect(page.getByRole("checkbox", { name: /acme\/payments/ })).not.toBeChecked();
  await expect(page.getByRole("button", { name: "Approve selected access", exact: true })).toBeDisabled();
  await expect(page.getByRole("checkbox", { name: /Run reviews/ })).not.toBeChecked();

  await page.getByRole("checkbox", { name: /acme\/payments/ }).check();
  await expect(page.getByRole("checkbox", { name: /acme\/billing/ })).not.toBeChecked();
  await noOverflow(page);
  await page.screenshot({ path: `/private/tmp/mcp-authorize-${info.project.name}.png`, fullPage: true });
  await page.getByRole("button", { name: "Approve selected access", exact: true }).click();
  await expect(page).toHaveURL(/settings\?tab=mcp&authorized=1/);
  expect(writes.find((w) => w.path === "/mcp/authorize" && w.method === "POST")?.body).toEqual({
    request_id: "req-1", repository_ids_by_group: { reviews: [22] }, scopes: ["reviews:read"], approve: true,
  });

  await page.goto("/mcp/authorize?request_id=req-1");
  await page.getByRole("button", { name: "Deny", exact: true }).click();
  await expect(page).toHaveURL(/settings\?tab=mcp&denied=1/);
  expect(writes.filter((w) => w.path === "/mcp/authorize" && w.method === "POST").at(-1)?.body).toEqual({
    request_id: "req-1", repository_ids_by_group: {}, scopes: [], approve: false,
  });

  await page.goto("/mcp/authorize?request_id=stale");
  await expect(page.getByRole("alert")).toContainText("expired");

  await page.goto("/mcp/authorize");
  await expect(page.getByRole("alert")).toContainText("missing its request");
});

test("one authorization can grant disjoint repositories and reuse an eligible selection", async ({ page }, info) => {
  const writes = await mockMcp(page);
  await page.route("**/api/v1/mcp/authorize?request_id=req-1", (route) => route.fulfill({ json: {
    ...authorizePreview,
    scopes: [
      ...authorizePreview.scopes,
      { name: "security:read", group: "security", label: "Read security", description: "Read saved scans." },
      { name: "instance:manage", group: "management", label: "Manage this instance", description: "Manage installations and members." },
    ],
    repositories_by_group: { reviews: repositories, security: repositories },
  } }));
  await page.goto("/mcp/authorize?request_id=req-1");
  const reviews = page.getByRole("group", { name: "Reviews repositories", exact: true });
  const security = page.getByRole("group", { name: "Security repositories", exact: true });
  await reviews.getByRole("checkbox", { name: "acme/payments" }).check();
  await expect(security.getByRole("checkbox", { name: "acme/payments" })).not.toBeChecked();
  await security.getByRole("button", { name: "Use repositories from Reviews" }).click();
  await expect(security.getByRole("checkbox", { name: "acme/payments" })).toBeChecked();
  await security.getByRole("checkbox", { name: "acme/payments" }).uncheck();
  await security.getByRole("checkbox", { name: "acme/billing" }).check();
  await expect(reviews.getByRole("checkbox", { name: "acme/billing" })).not.toBeChecked();
  await expect(page.getByRole("checkbox", { name: /Manage this instance/ })).not.toBeChecked();
  await page.getByRole("checkbox", { name: /Manage this instance/ }).check();
  await expect(page.getByRole("group", { name: "Management repositories", exact: true })).toHaveCount(0);
  await noOverflow(page);
  await page.screenshot({ path: `/private/tmp/mcp-unified-consent-${info.project.name}.png`, fullPage: true });
  await page.getByRole("button", { name: "Approve selected access", exact: true }).click();
  await expect(page).toHaveURL(/authorized=1/);
  expect(writes.find((write) => write.path === "/mcp/authorize")?.body).toEqual({
    request_id: "req-1", repository_ids_by_group: { reviews: [22], security: [23] },
    scopes: ["reviews:read", "security:read", "instance:manage"], approve: true,
  });
});

test("code consent explains separate source access and submits only selected repositories", async ({ page }, info) => {
  const writes = await mockMcp(page, { codeConsent: true });
  await page.goto("/mcp/authorize?request_id=req-1");
  await expect(page.getByText("Only repositories with code graphs enabled", { exact: false })).toBeVisible();
  await expect(page.getByRole("checkbox", { name: /Read code/ })).toBeChecked();
  await expect(page.getByRole("checkbox", { name: /Run reviews/ })).toHaveCount(0);
  await page.getByRole("checkbox", { name: /acme\/payments/ }).check();
  await page.getByRole("checkbox", { name: /Read code/ }).uncheck();
  await expect(page.getByRole("button", { name: "Approve selected access", exact: true })).toBeDisabled();
  await page.getByRole("checkbox", { name: /Read code/ }).check();
  for (const theme of ["light", "dark"]) {
    await page.evaluate(() => window.scrollTo(0, 0));
    const toggle = page.getByRole("button", { name: `Switch to ${theme} mode`, exact: true });
    if (await toggle.isVisible()) await toggle.click();
    await noOverflow(page);
    await page.screenshot({ path: `/private/tmp/mcp-code-consent-${info.project.name}-${theme}.png`, fullPage: true, animations: "disabled" });
  }
  await page.getByRole("button", { name: "Approve selected access", exact: true }).click();
  await expect(page).toHaveURL(/authorized=1/);
  expect(writes.find((w) => w.path === "/mcp/authorize")?.body).toEqual({
    request_id: "req-1", repository_ids_by_group: { code: [22] }, scopes: ["code:read"], approve: true,
  });
});

test("approval previews exact arguments and records approve or deny", async ({ page }, info) => {
  const writes = await mockMcp(page);
  await page.goto("/mcp/approvals/approval-1");
  await expect(page.getByRole("heading", { name: "Review this action", exact: true })).toBeVisible();
  await expect(page.getByText("Create a GitHub issue for finding finding-9 in acme/payments.")).toBeVisible();
  const args = page.getByRole("region", { name: "Exact arguments" }).or(page.locator("pre"));
  await expect(args.first()).toContainText('"finding_id": "finding-9"');
  await expect(args.first()).toContainText('"visibility": "public"');
  await noOverflow(page);
  await page.screenshot({ path: `/private/tmp/mcp-approval-${info.project.name}.png`, fullPage: true });

  await page.getByRole("button", { name: "Approve this action", exact: true }).click();
  await expect(page.getByRole("status")).toContainText("Approved. The agent may now run this exact action once.");
  expect(writes.find((w) => w.path === "/mcp/approvals/approval-1" && w.method === "POST")?.body).toEqual({ approve: true });

  await page.goto("/mcp/approvals/approval-1");
  await page.getByRole("button", { name: "Deny", exact: true }).click();
  await expect(page.getByRole("status")).toContainText("Denied. This action cannot run with this approval.");
  await expect(page.getByRole("button", { name: "Approve this action", exact: true })).toHaveCount(0);
  expect(writes.filter((w) => w.path === "/mcp/approvals/approval-1" && w.method === "POST").at(-1)?.body).toEqual({ approve: false });
  await page.route("**/api/v1/mcp/approvals/approval-1", (route) => route.fulfill({ json: { ...approvalDetail, denied_at: at } }));
  await page.reload();
  await expect(page.getByRole("status")).toContainText("Denied. This action cannot run with this approval.");
  await expect(page.getByRole("button", { name: "Approve this action", exact: true })).toHaveCount(0);
});

test("changing consent requests resets selections and errors", async ({ page }, info) => {
  const writes = await mockMcp(page);
  await page.route("**/api/v1/mcp/authorize?request_id=req-2", (route) => route.fulfill({ json: {
    ...authorizePreview, request_id: "req-2", client_name: "Second agent",
    repositories_by_group: { security: [{ id: 23, full_name: "acme/billing" }, { id: 24, full_name: "acme/orders" }] },
    scopes: [
      { name: "security:read", group: "security", label: "Read security", description: "Read saved scans." },
      { name: "security:run", group: "security", label: "Run scans", description: "Start security scans." },
    ],
  } }));
  await page.route("**/api/v1/mcp/authorize", (route) => {
    if (route.request().postDataJSON()?.request_id === "req-1") {
      return route.fulfill({ status: 409, json: { detail: "First request changed." } });
    }
    return route.fallback();
  });
  await page.goto("/mcp/authorize?request_id=req-1");
  await page.getByRole("checkbox", { name: /acme\/billing/ }).check();
  await page.getByRole("checkbox", { name: /Run reviews/ }).check();
  await page.getByRole("button", { name: "Approve selected access", exact: true }).click();
  await expect(page.getByRole("alert")).toContainText("First request changed.");
  await page.evaluate(() => {
    history.pushState(history.state, "", "/mcp/authorize?request_id=req-2");
    dispatchEvent(new PopStateEvent("popstate"));
  });
  await expect(page.getByText("Second agent", { exact: false })).toBeVisible();
  await expect(page.getByRole("checkbox", { name: /acme\/billing/ })).not.toBeChecked();
  await expect(page.getByRole("checkbox", { name: /acme\/orders/ })).not.toBeChecked();
  await expect(page.getByRole("checkbox", { name: /Read security/ })).toBeChecked();
  await expect(page.getByRole("checkbox", { name: /Run scans/ })).not.toBeChecked();
  await expect(page.getByRole("alert")).toHaveCount(0);
  await noOverflow(page);
  await page.screenshot({ path: `/private/tmp/mcp-consent-reset-${info.project.name}.png`, fullPage: true });
  await page.getByRole("checkbox", { name: /acme\/orders/ }).check();
  await page.getByRole("button", { name: "Approve selected access", exact: true }).click();
  await expect(page).toHaveURL(/authorized=1/);
  expect(writes.find((write) => write.path === "/mcp/authorize" && write.method === "POST")?.body).toEqual({
    request_id: "req-2", repository_ids_by_group: { security: [24] }, scopes: ["security:read"], approve: true,
  });
});

for (const approve of [true, false]) {
  test(`changing approval requests clears a previous ${approve ? "approval" : "denial"}`, async ({ page }, info) => {
    await mockMcp(page);
    await page.route("**/api/v1/mcp/approvals/approval-2", (route) => route.fulfill({ json: {
      ...approvalDetail, id: "approval-2", summary: "Second pending action.",
    } }));
    await page.goto("/mcp/approvals/approval-1");
    await page.getByRole("button", { name: approve ? "Approve this action" : "Deny", exact: true }).click();
    await expect(page.getByRole("status")).toContainText(approve ? "Approved." : "Denied.");
    await page.evaluate(() => {
      history.pushState(history.state, "", "/mcp/approvals/approval-2");
      dispatchEvent(new PopStateEvent("popstate"));
    });
    await expect(page.getByText("Second pending action.")).toBeVisible();
    await expect(page.getByRole("button", { name: "Approve this action", exact: true })).toBeEnabled();
    await expect(page.getByRole("button", { name: "Deny", exact: true })).toBeEnabled();
    await expect(page.getByText(approve ? "Approved." : "Denied.", { exact: false })).toHaveCount(0);
    await noOverflow(page);
    await page.screenshot({ path: `/private/tmp/mcp-approval-reset-${approve}-${info.project.name}.png`, fullPage: true });
  });
}

test("a late consent redirect cannot replace the current request", async ({ page }) => {
  await mockMcp(page);
  await page.route("**/api/v1/mcp/authorize?request_id=req-2", (route) => route.fulfill({ json: {
    ...authorizePreview, request_id: "req-2", client_name: "Second agent",
  } }));
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/api/v1/mcp/authorize", async (route) => {
    await pending;
    return route.fulfill({ json: { redirect_url: "/settings?tab=mcp&stale=1" } });
  });
  await page.goto("/mcp/authorize?request_id=req-1");
  await page.getByRole("checkbox", { name: /acme\/billing/ }).check();
  const response = page.waitForResponse((result) => result.request().method() === "POST"
    && new URL(result.url()).pathname === "/api/v1/mcp/authorize");
  await page.getByRole("button", { name: "Approve selected access", exact: true }).click();
  await expect(page.getByRole("button", { name: "Working…", exact: true })).toBeDisabled();
  try {
    await page.evaluate(() => {
      history.pushState(history.state, "", "/mcp/authorize?request_id=req-2");
      dispatchEvent(new PopStateEvent("popstate"));
    });
    await expect(page.getByText("Second agent", { exact: false })).toBeVisible();
  } finally {
    release();
  }
  await (await response).finished();
  await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  await expect(page).toHaveURL(/request_id=req-2/);
  await expect(page.getByRole("button", { name: "Approve selected access", exact: true })).toBeDisabled();
});

test("a late approval decision cannot settle the next action", async ({ page }) => {
  await mockMcp(page);
  await page.route("**/api/v1/mcp/approvals/approval-2", (route) => route.fulfill({ json: {
    ...approvalDetail, id: "approval-2", summary: "Second pending action.",
  } }));
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/api/v1/mcp/approvals/approval-1", async (route) => {
    if (route.request().method() === "GET") return route.fallback();
    await pending;
    return route.fulfill({ json: { approved: true } });
  });
  await page.goto("/mcp/approvals/approval-1");
  const response = page.waitForResponse((result) => result.request().method() === "POST"
    && result.url().endsWith("/mcp/approvals/approval-1"));
  await page.getByRole("button", { name: "Approve this action", exact: true }).click();
  await expect(page.getByRole("button", { name: "Working…", exact: true })).toBeDisabled();
  try {
    await page.evaluate(() => {
      history.pushState(history.state, "", "/mcp/approvals/approval-2");
      dispatchEvent(new PopStateEvent("popstate"));
    });
    await expect(page.getByText("Second pending action.")).toBeVisible();
  } finally {
    release();
  }
  await (await response).finished();
  await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  await expect(page.getByRole("button", { name: "Approve this action", exact: true })).toBeEnabled();
  await expect(page.getByText("Approved.", { exact: false })).toHaveCount(0);
});
