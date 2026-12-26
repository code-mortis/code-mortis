import { reactErrorHandler } from "@sentry/react";
import React, { lazy, Suspense, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  createBrowserRouter,
  matchPath,
  NavLink,
  Navigate,
  Route,
  RouterProvider,
  Routes,
  useNavigate,
  useLocation,
  useParams,
} from "react-router-dom";
import { QueryCache, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Github } from "lucide-react";
import { accessLost, api, ApiError, setCsrf, useAction, useApi, type Schema } from "./api";
import { Button } from "./components/ui/button";
import { Input } from "./components/ui/input";
import {
  Empty,
  ErrorNotice,
  Field,
  Loading,
} from "./components/common";
import { Repositories, PullDetail, RunDetail } from "./reviews";
import { Inbox } from "./inbox";
import { AppSidebar } from "./components/app-sidebar";
import { OrganizationReviewRules } from "./components/organization-review-rules";
import { OrganizationSettings } from "./components/organization-settings";
import { Brand } from "./components/brand";
import raven from "./assets/raven.svg";
import logo from "./assets/logo.svg";
import { AppHeader } from "./components/app-header";
import { WorkspaceProgress, WorkspaceProgressFallback, WorkspaceProgressProvider } from "./components/workspace-progress";
import { AppBreadcrumb } from "./components/app-breadcrumb";
import { RepositoryActivity } from "./components/repository-activity";
import { RepositoryQuickView } from "./components/repository-quick-view";
import { RepositorySummary } from "./components/repository-summary";
import { RepositoryDirectory, LegacyAnalytics } from "./components/repository-directory";
import { WorkspaceNavigationProvider, useWorkspaceNavigation } from "./hooks/use-workspace-navigation";
import { SidebarProvider } from "./components/ui/sidebar";
import { Toaster } from "./components/ui/sonner";
import { TooltipProvider } from "./components/ui/tooltip";
import { SettingsPage } from "./settings";
import { McpAuthorizePage, McpApprovalPage } from "./mcp";
import { applyAppearance, readAppearance, type ColorMode, type ThemeId } from "./lib/appearance";
import { isBackgroundConnectionError } from "./hooks/use-background-generation";
import { initBrowserSentry } from "./sentry";
import "./index.css";

void initBrowserSentry();

const Analytics = lazy(() => import("./analytics"));
const SecurityRepository = lazy(() => import("./security").then((module) => ({ default: module.SecurityRepository })));
const SecurityScan = lazy(() => import("./security").then((module) => ({ default: module.SecurityScan })));
const RepositoryCodeGraph = lazy(() => import("./repository-code-graph"));
const RepositoryChat = lazy(() => import("./repository-chat"));
const RepositoryChatArtifacts = lazy(() => import("./repository-chat-artifacts"));
const RepositoryGraphFile = lazy(() => import("./repository-code-graph").then((module) => ({ default: module.RepositoryGraphFile })));

function NavigationError() {
  const { directory } = useWorkspaceNavigation();
  const path = useLocation().pathname;
  if (!directory.error || /^\/(?:repositories|organizations)(?:\/|$)/.test(path) || path === "/analytics") return null;
  return <div className="mb-4 space-y-2"><ErrorNotice error={directory.error} /><Button variant="outline" onClick={() => directory.refetch()}>Retry repositories</Button></div>;
}

function RepositoryOverview({ analytics = false, admin = false }: { analytics?: boolean; admin?: boolean }) {
  const route = useLocation();
  const { repositoryId } = useParams();
  const params = new URLSearchParams(route.search);
  const { directory, repository: listedRepository } = useWorkspaceNavigation();
  const repository = listedRepository ?? (directory.error && isBackgroundConnectionError(directory.error)
    ? directory.data?.find((row) => String(row.id) === repositoryId)
    : undefined);
  const directoryError = directory.error && <div className="space-y-3">
    <ErrorNotice error={directory.error} /><Button variant="outline" onClick={() => directory.refetch()}>Retry repositories</Button>
  </div>;
  if (directory.isPending) return <Loading />;
  if (directory.error && !repository) return directoryError;
  if (!repository) return <Empty title="Repository unavailable">Choose a repository from the navigation.</Empty>;
  if (!analytics && ["tab", "period", "start", "end", "ordering", "severity", "category", "status", "repo"].some((key) => params.has(key))) {
    return <Navigate to={{ pathname: `/repositories/${repository.id}/analytics`, search: route.search, hash: route.hash }} state={route.state} replace />;
  }
  if (!analytics) return <>
    {directoryError && <div className="mb-4">{directoryError}</div>}
    <RepositorySummary key={`summary-${repository.id}`} repository={repository} admin={admin} />
    <RepositoryQuickView repository={repository} />
    <RepositoryActivity key={repository.id} repositoryId={repository.id} />
  </>;
  return <>
    {directoryError && <div className="mb-4">{directoryError}</div>}
    <Suspense fallback={<WorkspaceProgressFallback />}><Analytics key={repository.id} repository={repository} /></Suspense>
  </>;
}

const initialAppearance = readAppearance();
const initialDark = initialAppearance.mode === "dark" || (initialAppearance.mode === "system" && matchMedia("(prefers-color-scheme: dark)").matches);
applyAppearance(initialAppearance.theme, initialDark);

// Lost access lasts until a refresh succeeds: a later temporary error must not show the hidden content again.
const lostAccess = new WeakMap<object, Error>();
const cache = new QueryClient({
  queryCache: new QueryCache({
    onError: (error, query) => {
      if (accessLost(error)) lostAccess.set(query, error);
      else if (lostAccess.has(query)) query.setState({ error: lostAccess.get(query) });
    },
    onSuccess: (_, query) => { lostAccess.delete(query); },
  }),
  defaultOptions: { queries: { staleTime: 15000, refetchOnWindowFocus: true } },
});
function Setup({ configured }: { configured: boolean }) {
  const route = useLocation();
  const [token, setToken] = useState("");
  const [organization, setOrganization] = useState("");
  const [error, setError] = useState<unknown>();
  const [busy, setBusy] = useState(false);
  const params = new URLSearchParams(route.search);
  const authErrors: Record<string, string> = {
    expired:
      "This attempt expired or was already used. Start again in this browser.",
    cancelled: "GitHub sign-in was cancelled. You can try again.",
    provider: "GitHub could not complete authorization. Start a new attempt.",
    membership: "Ask the instance administrator to allow your GitHub account.",
    installation_cancelled:
      "Installation was cancelled. You can start again from Settings.",
    installation_admin:
      "An instance administrator must connect this installation.",
    installation_denied:
      "GitHub did not confirm access to this installation. Check your permissions and retry.",
  };
  const authError = authErrors[params.get("auth_error") ?? ""];
  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(undefined);
    try {
      const result = await api<{ action: string; manifest: object }>(
        "/setup/manifest",
        "POST",
        { organization },
        { "x-setup-token": token },
      );
      const form = document.createElement("form");
      form.method = "POST";
      form.action = result.action;
      const input = document.createElement("input");
      input.type = "hidden";
      input.name = "manifest";
      input.value = JSON.stringify(result.manifest);
      form.append(input);
      document.body.append(form);
      form.submit();
    } catch (e) {
      setError(e);
      setBusy(false);
    }
  }
  return (
    <div className="mx-auto grid min-h-svh max-w-lg content-center items-center gap-12 px-6 py-16 md:max-w-6xl md:grid-cols-2 lg:gap-20 lg:py-28">
      <section className="min-w-0">
        <div className="flex items-end gap-3">
          <img src={logo} alt="Code Mortis" width="232" height="192" className="h-10 w-auto shrink-0 -translate-y-1" />
          <h1 className="text-3xl font-semibold tracking-tight">
            {configured
              ? "Connect your GitHub account."
              : "Give your reviews a home."}
          </h1>
        </div>
        <p className="mt-4 leading-relaxed text-muted-foreground">
          {configured
            ? "Your GitHub App is registered. Next, authorize your GitHub account, install the app on selected repositories, and choose a model connection."
            : "Register a GitHub App for this instance. GitHub requires Contents: Read and write to resolve or reopen review threads. You choose which repositories it can access when installing it."}
        </p>
        {authError && (
          <div
            role="alert"
            className="mt-6 rounded border border-destructive/30 p-4 text-sm"
          >
            <p>{authError}</p>
            <p className="mt-2 text-xs text-muted-foreground">
              Diagnostic: {params.get("diagnostic")}
            </p>
          </div>
        )}
        {configured ? (
          <Button asChild className="mt-8">
            <a href="/api/v1/auth/login">
              <Github />
              Continue with GitHub
            </a>
          </Button>
        ) : (
          <form onSubmit={submit} className="mt-8 space-y-5">
            <ErrorNotice error={error} />
            <Field
              label="Bootstrap token"
              hint="Copy only the CM_BOOTSTRAP_TOKEN value from .env.dev for development, or .env for the server. Each instance has its own token."
            >
              {(id) => (
                <Input
                  id={id}
                  required
                  type="password"
                  autoComplete="off"
                  value={token}
                  onChange={(e) => setToken(e.target.value)}
                />
              )}
            </Field>
            <Field
              label="GitHub organization (optional)"
              hint="Leave blank to register the app under your personal account."
            >
              {(id) => (
                <Input
                  id={id}
                  value={organization}
                  onChange={(e) => setOrganization(e.target.value)}
                  placeholder="your-team"
                />
              )}
            </Field>
            <Button disabled={busy} type="submit">
              {busy ? "Opening GitHub…" : "Register GitHub App"}
              <Github />
            </Button>
          </form>
        )}
        <p className="mt-10 text-xs leading-relaxed text-muted-foreground">
          Self-hosted. Your repositories, your model connections.
          <br />
          Access is limited to people allowed by your administrator.
        </p>
      </section>
      <img src={raven} alt="" width="490" height="389" className="h-auto w-full max-w-xs -scale-x-100 justify-self-center md:max-w-lg" />
    </div>
  );
}
function App() {
  const setup = useApi<{
    configured: boolean;
    public_url: string;
    configuration_errors?: string[];
  }>("/setup/status");
  const session = useApi<Schema["UserOut"]>(
    "/auth/me",
    false,
    setup.data?.configured === true,
  );
  const action = useAction();
  const navigate = useNavigate();
  const route = useLocation();
  const logoutRequest = useRef<string>(undefined);
  const [mode, setMode] = useState<ColorMode>(initialAppearance.mode);
  const [colorTheme, setColorTheme] = useState<ThemeId>(initialAppearance.theme);
  const [dark, setDark] = useState(initialDark);
  useLayoutEffect(() => {
    const system = matchMedia("(prefers-color-scheme: dark)");
    const apply = () => {
      const resolvedDark = mode === "dark" || (mode === "system" && system.matches);
      applyAppearance(colorTheme, resolvedDark);
      setDark(resolvedDark);
    };
    apply();
    try {
      localStorage.setItem("theme", mode);
      localStorage.setItem("color-theme", colorTheme);
    } catch { /* Keep the current selection usable without persistent storage. */ }
    system.addEventListener("change", apply);
    return () => system.removeEventListener("change", apply);
  }, [mode, colorTheme]);
  useEffect(() => {
    setCsrf(session.data?.csrf ?? "");
  }, [session.data]);
  const signOut = action.mutateAsync;
  useEffect(() => {
    if (!session.data || route.state?.signOut !== true || logoutRequest.current === route.key) return;
    logoutRequest.current = route.key;
    void signOut({ path: "/auth/logout" }).then(() => {
      setCsrf("");
      cache.clear();
      window.location.replace("/");
    }).catch(() => {});
  }, [session.data, route.state, route.key, signOut]);
  if (setup.isPending || (setup.data?.configured && session.isPending))
    return (
      <header className="relative flex min-h-14 items-center border-b bg-background px-4 sm:px-8">
        <img src={logo} alt="Code Mortis" className="h-7 w-auto" width="232" height="192" />
        <WorkspaceProgress />
      </header>
    );
  if (setup.error)
    return (
      <div className="mx-auto max-w-lg p-8">
        <ErrorNotice error={setup.error} />
        <Button className="mt-4" onClick={() => setup.refetch()}>
          Retry connection
        </Button>
      </div>
    );
  if (setup.data?.configuration_errors?.length)
    return (
      <div className="mx-auto max-w-lg space-y-4 p-8">
        <Brand />
        <h1 className="text-xl font-semibold">Check instance configuration</h1>
        {setup.data.configuration_errors.map((message) => (
          <p key={message} role="alert" className="text-sm">
            {message}
          </p>
        ))}
        <Button onClick={() => setup.refetch()}>Check again</Button>
      </div>
    );
  if (new URLSearchParams(route.search).has("auth_error"))
    return <Setup configured={setup.data?.configured ?? false} />;
  if (!setup.data?.configured || session.error?.status === 401)
    return <Setup configured={setup.data?.configured ?? false} />;
  if (!session.data)
    return (
      <div className="mx-auto max-w-lg p-8">
        <Brand />
        <div className="mt-8">
          <ErrorNotice error={session.error} />
        </div>
        <Button asChild className="mt-6">
          <a href="/api/v1/auth/login">Try another GitHub account</a>
        </Button>
      </div>
    );
  return (
    <WorkspaceNavigationProvider>
    <SidebarProvider className="flex-col">
      <a href="#main-content" onClick={(event) => {
        event.preventDefault();
        document.getElementById("main-content")?.focus();
      }} className="sr-only z-50 rounded-md bg-background px-4 py-3 text-sm font-medium focus:not-sr-only focus:fixed focus:left-4 focus:top-3">Skip to content</a>
      <AppHeader user={session.data} onLogout={() => { void navigate("/", { state: { signOut: true } }); }} signingOut={action.isPending} dark={dark} onToggleTheme={() => setMode(dark ? "light" : "dark")} />
      <div className="flex min-w-0 flex-1">
      <AppSidebar admin={session.data.role === "admin"} />
      <DocumentTitle />
      <div className="min-w-0 flex-1">
        <main id="main-content" tabIndex={-1} className="@container/main min-w-0 px-5 py-6 sm:px-8 lg:py-8 has-[[data-slot=breadcrumb]]:pt-4">
          <div className={`mx-auto ${matchPath("/repositories/:repositoryId/overview", route.pathname) ? "max-w-4xl" : "max-w-6xl"}`}>
            <NavigationError />
            <AppBreadcrumb admin={session.data.role === "admin"} />
            <ErrorNotice error={action.error} />
            <Routes>
              <Route path="/" element={<Inbox admin={session.data.role === "admin"} />} />
              <Route path="/analytics" element={<LegacyAnalytics />} />
              <Route path="/repositories/:repositoryId/overview" element={<RepositoryOverview admin={session.data.role === "admin"} />} />
              <Route path="/repositories/:repositoryId/analytics" element={<RepositoryOverview analytics />} />
              <Route path="/repositories/:repositoryId/code-graph" element={<Suspense fallback={<WorkspaceProgressFallback />}><RepositoryCodeGraph key={`${session.data.id}:${session.data.csrf}`} admin={session.data.role === "admin"} /></Suspense>} />
              <Route path="/repositories/:repositoryId/chat/artifacts" element={<Suspense fallback={<WorkspaceProgressFallback />}><RepositoryChatArtifacts key={`${session.data.id}:${session.data.csrf}`} admin={session.data.role === "admin"} /></Suspense>} />
              <Route path="/repositories/:repositoryId/chat" element={<Suspense fallback={<WorkspaceProgressFallback />}><RepositoryChat key={`${session.data.id}:${session.data.csrf}`} admin={session.data.role === "admin"} /></Suspense>} />
              <Route path="/repositories/:repositoryId/code/file" element={<Suspense fallback={<WorkspaceProgressFallback />}><RepositoryGraphFile key={`${session.data.id}:${session.data.csrf}`} /></Suspense>} />
              <Route path="/organizations/:owner/repositories" element={<RepositoryDirectory admin={session.data.role === "admin"} />} />
              <Route path="/organizations/:owner/custom-rules" element={<OrganizationReviewRules admin={session.data.role === "admin"} />} />
              <Route path="/organizations/:owner/settings" element={<OrganizationSettings admin={session.data.role === "admin"} />} />
              <Route path="/repositories" element={<RepositoryDirectory admin={session.data.role === "admin"} />} />
              <Route path="/security" element={<Navigate to="/repositories" replace />} />
              <Route path="/security/repositories/:id" element={<Suspense fallback={<WorkspaceProgressFallback />}><SecurityRepository user={session.data} /></Suspense>} />
              <Route path="/security/scans/:id" element={<Suspense fallback={<WorkspaceProgressFallback />}><SecurityScan user={session.data} /></Suspense>} />
              <Route
                path="/repositories/:repositoryId"
                element={<Repositories admin={session.data.role === "admin"} />}
              />
              <Route
                path="/repositories/:repositoryId/settings"
                element={<Repositories admin={session.data.role === "admin"} section="settings" />}
              />
              <Route
                path="/repositories/:repositoryId/custom-rules"
                element={<Repositories admin={session.data.role === "admin"} section="custom-rules" />}
              />
              <Route path="/pulls/:id" element={<PullDetail key={`${session.data.id}:${session.data.csrf}`} admin={session.data.role === "admin"} />} />
              <Route path="/runs/:id" element={<RunDetail user={session.data} />} />
              <Route
                path="/settings"
                element={<SettingsPage user={session.data} mode={mode} theme={colorTheme} dark={dark} onModeChange={setMode} onThemeChange={setColorTheme} />}
              />
              <Route
                path="/settings/api-tokens/new"
                element={<SettingsPage creatingToken user={session.data} mode={mode} theme={colorTheme} dark={dark} onModeChange={setMode} onThemeChange={setColorTheme} />}
              />
              <Route path="/mcp/authorize" element={<McpAuthorizePage />} />
              <Route path="/mcp/approvals/:id" element={<McpApprovalPage />} />
              <Route
                path="/setup"
                element={<Navigate to="/settings?tab=github" replace />}
              />
              <Route
                path="*"
                element={
                  <Empty title="Page not found">
                    <NavLink className="underline" to="/">
                      Return to inbox
                    </NavLink>
                  </Empty>
                }
              />
            </Routes>
          </div>
        </main>
      </div>
      </div>
      <Toaster theme={dark ? "dark" : "light"} />
    </SidebarProvider>
    </WorkspaceNavigationProvider>
  );
}
class ErrorBoundary extends React.Component<
  { children: React.ReactNode },
  { failed: boolean }
> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    return this.state.failed ? (
      <div className="p-8">
        <ErrorNotice
          error={
            new ApiError(
              500,
              "This page could not be displayed. Refresh to try again.",
            )
          }
        />
        <Button className="mt-4" onClick={() => window.location.reload()}>
          Refresh page
        </Button>
      </div>
    ) : (
      this.props.children
    );
  }
}
// Each page names itself in its h1, so the tab title follows that heading instead of every page setting its own.
function DocumentTitle() {
  const repositoryName = useWorkspaceNavigation().repository?.full_name;
  useEffect(() => {
    const main = document.getElementById("main-content");
    if (!main) return;
    const update = () => {
      const heading = main.querySelector("h1")?.textContent?.replace(/\s+/g, " ").trim();
      const title = [heading, repositoryName !== heading && repositoryName, "Code Mortis"].filter(Boolean).join(" · ");
      if (document.title !== title) document.title = title;
    };
    update();
    const observer = new MutationObserver(update);
    observer.observe(main, { childList: true, subtree: true, characterData: true });
    return () => { observer.disconnect(); document.title = "Code Mortis"; };
  }, [repositoryName]);
  return null;
}

const router = createBrowserRouter([{ path: "*", element: <ErrorBoundary><App /></ErrorBoundary> }]);

createRoot(document.getElementById("root")!, {
  onUncaughtError: reactErrorHandler(),
  onCaughtError: reactErrorHandler(),
  onRecoverableError: reactErrorHandler(),
}).render(
  <React.StrictMode>
    <ErrorBoundary>
      <QueryClientProvider client={cache}>
        <WorkspaceProgressProvider>
          <TooltipProvider>
            <RouterProvider router={router} />
          </TooltipProvider>
        </WorkspaceProgressProvider>
      </QueryClientProvider>
    </ErrorBoundary>
  </React.StrictMode>,
);
