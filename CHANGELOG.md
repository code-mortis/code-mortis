# Changelog

## Unreleased

- The App bundles [Mortis Engine 0.1.23](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.23), which includes [0.1.22](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.22), [0.1.21](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.21), [0.1.20](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.20), [0.1.19](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.19) and [0.1.18](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.18).
- Reviews, security scans, assessments, fix verification, summaries and model lists now run through Mortis Engine. The App keeps no copy of the Engine logic. Repair of an invalid model answer and the narrowed request after an output limit follow the Engine rules. The first request of each file is the same as before.
- A review saved by the earlier review workflow that has no saved analysis cannot continue. The App cancels it with a message. Start a new review. The first automatic review of each pull request after the upgrade is a full review, not an incremental one.
- Template files follow the Engine rule: a source template such as `config.py.in` is reviewed, a `Dockerfile.j2` is not.
- A security scan no longer fails when one saved finding is invalid. The scan sets that finding aside, continues with the others and is partial. The problem names the finding, and its row stays as it is. A saved secret finding with invalid redaction metadata still fails the scan, before any source is read, and the error now names the finding.
- A provider answer of HTTP 402 (no credit balance) is reported as a quota error. Before, it was a provider error with unknown token use, which could block a whole review.
- Connections to Anthropic and Amazon Bedrock request prompt caching, so later tool rounds of a review read their earlier input from the cache at a lower price. When the model calls no tool, the input of that request can cost up to 25% more. If an endpoint or model rejects the cache fields, set `{"prompt_caching": false}` in **Provider options JSON**.
- Security scans work again for Go repositories. Trivy's notice that a severity came from another vendor no longer makes a scan partial.
- Reviews, chat, the graph and the AI part of scans exclude more credential files, such as `.npmrc`, `.netrc`, `id_rsa` and `*.env`. The file policy version changes from 4 to 5.
- With **Engine default**, a new review runs two passes over all reviewed files at the same time (**Second pass**: **All reviewed files, at the same time**), but not in an incremental review. In the Engine benchmark, at high effort, this took about a third less time and used about 25% more tokens than the earlier default, which read again only the files with first-pass findings.
- While a review reads its files twice at the same time, its progress also shows how many files were read once. A file counts as complete only after both passes.
- New reviews also send related files of the changed code, such as its imports, build manifest and test support, up to 24 KiB for each request.
- New reviews assess all proposed findings at the same time and then merge the ones that report the same problem. The most severe one stays, so GitHub gets one comment. The others show **Merged duplicate** in the assessment list. If the merge fails, every finding stays and the assessment is partial. Reviews that started before the upgrade finish with the earlier rules, one proposed finding at a time.
- If the finding history changes during the assessment of a new review, for example by a reply on GitHub, the review assesses with the new history, up to two more times; unchanged requests use no more tokens. After a further change, it withholds the results, and you can retry the assessment.
- Reviews, fix verification and security scans check at most once a second whether they were stopped while Mortis Engine prepares a request. Before, one proposed finding on a pull request with many earlier findings could cause thousands of database checks and delay the review by minutes.
- A new default model or name of an AI connection no longer stops the reviews, security scans and chat messages that are running. They finish with the model that they started with. A new API key, provider, endpoint or provider option still stops all of them.
- Chat shows when the AI provider limits requests and when the App tries again. Before, the message stayed at "Writing the answer…" for up to 15 minutes.
- A connection test runs on the chat worker, so it no longer waits until a running review finishes.
- New repositories use **Engine default** for the **Second pass**. Mortis Engine then decides for each review. An explicit **Second pass** value still turns off incremental reviews for that repository. Existing repositories keep their setting. An organization template that has a saved **Second pass** value still decides for its new repositories. A template saved before v0.1.10 now uses **Engine default**, also when an administrator applies it to existing repositories; the preview shows that change.
- A new review takes its review policies from Mortis Engine and saves them with the run. A later Engine upgrade then changes new reviews only, and the App repeats no Engine rule for them.
- A new API key or extra header value must have at least 8 characters. The App removes every occurrence of these values from source and reports, so a short placeholder damaged file paths. Saved connections continue to work, but a shorter saved value still causes this damage: replace it with a longer value.
- New reviews use the low-severity review scope of [Mortis Engine 0.1.17](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.17) (`review-scope/v1`). They also report style, formatting, naming, readability, maintainability, test, documentation and accessibility problems in the changed code, when the current source confirms them. Speculation stays excluded at every sensitivity, and **Low noise** reviews leave these problems out. Reviews therefore publish more findings and use more tokens: in the Engine benchmark (12 pull requests of the ReviewBench dev set, one model), total tokens were about 2.1 times higher and the precision of published findings decreased from 83.3% to 73.5%. To limit use, set **Analysis token budget** and **Assessment token budget** in the repository review settings.
- Automatic resolution accepts a fix only when the evidence is in the file of the finding, in the original and in the current revision. Before, evidence from any supplied file was sufficient. A finding in a file that was deleted is therefore not resolved automatically; it stays open with an uncertain verification.
- A suggested change to a Python file is not offered when it would cause a syntax error in that file.
- Requests to an AI provider connect only to the address that passed the endpoint check, and model discovery does this too. Model discovery no longer uses proxy environment variables, like the other provider requests.
- Provider endpoints and protocols now come from Mortis Engine. The provider list adds OpenCode Go, and the default URLs of Novita and Tencent Hunyuan Token Plan change for new connections. Saved connections keep their URL.
- **Provider options JSON** follows the Engine rules when you save a connection. `extra_body` can no longer set fields that Code Mortis controls, such as `tool_choice`, `store`, `prompt_cache_key` or a dotted key such as `messages.0`. Before, these values were saved and the review failed later. A saved connection continues to work until you edit it.
- Security scans withhold a request when a nested path or identifier in its context contains credential material. Before, only top-level values were checked.
- Reviews lose fewer results when a model answers incorrectly (`final-repair/v1`). An invalid answer already got a repair request while the review effort still permitted more rounds. Now it also gets one repair request, without source tools, when the model used all rounds to read source. An answer that is not readable JSON now gets the same repair requests. Before, all files and findings in these answers were lost.
- Backend Sentry reports contain fewer false errors. A job is reported only when it does not run again. A GitHub outage during a page request goes to the API log instead, and a summary or check that waits for removed GitHub access is not an error. A report of a failed AI request now has the error code and the HTTP status of the provider as tags.
- When the download of the pull request commits reaches the 6-minute limit, a review repeats it once, if its own time limit allows it. Before, one stalled connection to GitHub ended the review.
- When the file policy of a repository changes, its earlier chats stay in **Previous chats** as locked. The file policy includes the file exclusions and the Code Graph limits. You can see the title and delete the chat, but not open it. Before, these chats disappeared from the list. If you change the settings back to their earlier values, the chat opens again.

### Upgrade

Back up PostgreSQL and `CM_ENCRYPTION_KEY`. One migration adds a column to the assessment table; saved results do not change. There are no new environment variables since v0.1.10. Runs started before the upgrade keep their saved scope and repair limit, even when you retry an assessment. The first incremental review after the upgrade analyzes all eligible files, because the new policies are part of the comparison. Drain review, chat and graph work before you replace the workers: an interrupted review must start again. Because the file policy changes, earlier chats are locked and every repository with Code Graph enabled indexes again.

## 0.1.10

- Fixes assessment for repositories with **Incremental automatic reviews** on. Every candidate failed with "The existing workflow plan has a different owner or immutable source", so the review saved no findings and showed "Review complete with warnings". No provider call was made for these assessments. To assess the withheld candidates of an affected run, retry its assessment after the upgrade. The saved analysis stays and is not run again.
- The App bundles [Mortis Engine 0.1.17](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.17). **Code Graph** now reads valid syntax that the Tree-sitter grammars reject, for example a bare `&` in a JSX attribute or Java module imports, and one file whose whole parse tree is an error no longer stops the extraction of a repository. Every enabled repository indexes again after the upgrade. Until then, review graph context is omitted. Reviews keep their reporting scope: the App does not turn on the low-severity review scope of Engine 0.1.17.
- New **Second pass** review setting, for each repository and in the organization review defaults. The organization value is copied to new repositories and to existing repositories when an administrator applies the template. `Files with first-pass findings` revisits only review units where the first pass nominated a candidate. `All reviewed files` revisits every unit that the first pass completed. The pass asks for additional defects only, drops exact repeats, and sends new candidates to the normal assessment. It uses the same analysis token budget and deadline, so it uses more tokens. When it is on, incremental reviews analyze the full diff. If the second pass fails, the first-pass findings and coverage stay and the review is partial. The default is `Off`.
- New reviews include test files as review targets, for example `test_*.py`, `*.test.ts` and files under `__tests__/`. A pull request that changes tests therefore uses more tokens. Fixtures, snapshots, `testdata` and generated files stay excluded. To exclude tests again, add their globs to the repository or organization exclusions, for example `tests/**, **/test_*.py, **/*.test.ts`. Runs started before the upgrade keep their saved scope.
- Findings have a **Board** layout. Choose **List** or **Board** beside the finding filters on a pull request or on a repository's **Security** page. The pull request board has **Open**, **Resolved** and **Dismissed** columns. The security board has **Open**, **Accepted risk**, **False positive** and **Resolved** columns. Drag a card to change its status, if you have write access. A dismissal and each security change ask for a reason. Only a new scan resolves a security finding. This browser keeps your choice for each page.
- The **Code** tab of a pull request is now **Changes**. Saved links still work. Toolbar buttons have shorter labels, for example **Review**, **Ask**, **View** and **Settings**. Candidates found during analysis show **Awaiting assessment**. A finding that waits for GitHub pulses in the list, and a failed sync shows **Sync needs attention**.
- Fixes **Continue with GitHub**. When GitHub rejects an expired sign-in code or cannot be reached, the sign-in page shows the error. Before, the App returned a server error.
- Security scans use Trivy 0.77.0. It reads Bun workspaces, which made a scan fail before, and it reports the correct names of nested Bun packages.
- Updates `certifi`, `authlib`, `joserfc` and `opentelemetry-api` to versions without known vulnerabilities. The new `certifi` removes the root certificate that the compromised eMudhra intermediate certificates use (`emSign ECC Root CA - G3`).

### Upgrade

Back up PostgreSQL and `CM_ENCRYPTION_KEY`. Drain review, chat and graph work before you replace the workers. Download `compose.yaml` and `manage.py` from the v0.1.10 GitHub Release into your existing Compose project. Keep its `.env` and volumes. Run `docker compose pull` followed by `docker compose up -d --wait --remove-orphans`.

There are no migrations and no new environment variables since v0.1.9. The first incremental review after the upgrade analyzes all eligible files, because the Engine version is part of the comparison. Every repository with Code Graph enabled indexes again.

For Coolify, `compose.coolify.yaml` selects `codemortis/code-mortis:0.1.10`. Redeploy the existing resource after the image is published. [Coolify deployment instructions](https://github.com/code-mortis/code-mortis#deploy-with-coolify)

## 0.1.9

- Fixes **Repository chat** on Claude connections after v0.1.8. Some answers failed with "The provider returned a malformed response." because Claude wrote prose before the JSON answer. The App bundles [Mortis Engine 0.1.15](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.15), which asks for only the JSON answer and, if prose still comes first, takes the JSON object at the end of the answer. Every answer is still checked against the full schema.

### Upgrade

Back up PostgreSQL and `CM_ENCRYPTION_KEY`. Drain review, chat and graph work before you replace the workers. Download `compose.yaml` and `manage.py` from the v0.1.9 GitHub Release into your existing Compose project. Keep its `.env` and volumes. Run `docker compose pull` followed by `docker compose up -d --wait --remove-orphans`.

There are no migrations and no new environment variables since v0.1.8. The first incremental review after the upgrade analyzes all eligible files, because the Engine version is part of the comparison.

For Coolify, `compose.coolify.yaml` selects `codemortis/code-mortis:0.1.9`. Redeploy the existing resource after the image is published. [Coolify deployment instructions](https://github.com/code-mortis/code-mortis#deploy-with-coolify)

## 0.1.8

- The App bundles [Mortis Engine 0.1.14](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.14). Pull request reviews, assessments, verification and security scans now work on **Claude** connections (Anthropic API and Amazon Bedrock). Before, Anthropic rejected their response schemas with HTTP 400, because Claude structured outputs do not accept limits such as `minimum`, `maximum` and `maxItems`. The Engine now moves these limits into the field descriptions, and the App still checks each response against the full schema.
- **Repository chat** answers work on Claude connections. Anthropic cannot compile the large answer schema, so the Engine sends the request once more without the schema constraint and with the schema in the system prompt. This first rejection occurs before generation and uses no tokens. Without the constraint, Claude can return an invalid answer more often, mostly on small models. The App checks each answer and tries one repair, as before.
- A schema rejection now shows "The selected provider cannot compile this response schema." or "The selected provider rejected a keyword in the response schema." in place of "The provider rejected the inference request."

### Upgrade

Back up PostgreSQL and `CM_ENCRYPTION_KEY`. Drain review, chat and graph work before you replace the workers. Download `compose.yaml` and `manage.py` from the v0.1.8 GitHub Release into your existing Compose project. Keep its `.env` and volumes. Run `docker compose pull` followed by `docker compose up -d --wait --remove-orphans`.

There are no migrations and no new environment variables since v0.1.7. The first incremental review after the upgrade analyzes all eligible files, because the Engine version is part of the comparison.

For Coolify, `compose.coolify.yaml` selects `codemortis/code-mortis:0.1.8`. Redeploy the existing resource after the image is published. [Coolify deployment instructions](https://github.com/code-mortis/code-mortis#deploy-with-coolify)

## 0.1.7

- The App bundles [Mortis Engine 0.1.13](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.13) and takes its review and assessment rules from the Engine. The App no longer keeps its own copy of these rules. New reviews use PR prompt `mortis-pr-prompt/v3`: the review also reports likely defects on unchanged lines that a changed caller, lock, contract or control flow makes reachable. Assessment confirms a defect when normal operation can trigger it and the supplied source does not rule it out.
- With the **Low noise** sensitivity, each confirmed candidate gets a second assessment that tries to refute it. Only a candidate that survives is published. This uses more assessment tokens, so a tight assessment token budget may need to be raised. **Balanced** and **Broad** are unchanged.
- Each new review records its assessment rules. Reviews started before the upgrade, and their assessment retries, keep the earlier rules. An interrupted review that resumes after the upgrade keeps its saved prompt and built-in review rule.
- **Repository chat** can propose review rules. Choose **Suggest rules** on a repository's **Custom rules** page, or ask the chat for rules. An answer holds up to 10 new rules, plus edits or deletions of saved repository rules, each with a reason and cited sources. Administrators save the rules. Edits, deletions and **Apply all** ask for confirmation first, and a change is not applied when its saved rule changed after the answer.
- **Repository chat** can propose three actions: start a pull request review, run a security scan, or change a finding's status. Nothing runs until you confirm it in a dialog, and the App checks your permissions again. A dismissal or a security finding change needs your own reason. A chat about a pull request changes only the review findings of that pull request.
- In the chat box, type `@` to insert an indexed file or an open pull request. Answers can suggest up to three follow-up questions. Charts and diagrams show inline, with **Copy** and **Open artifact** actions. Finding and file sources open in a side sheet. The chat remembers your last model and reasoning effort in this browser.
- The pull request page shows the latest review as a stage card. A finished review stays running, with the stage **Publishing to GitHub**, until its comments are sent to GitHub. The inbox, the activity list and the repository status also show it as running.
- When new commits arrive, the PR summary keeps its earlier text if the model finds that it still describes the complete change. The App reuses an earlier summary only when it has the same language and diagram setting and its review covered every file of the new review.
- Review summaries and the PR summary on GitHub end with a "Reviewed by Code Mortis" line that links to codemortis.dev.
- Reviews and security scans list candidates while file analysis still runs, as **Found · awaiting assessment**. The **Resolved** tab of a review run lists fixes as fix verification finishes, with their GitHub state, such as **Fixed · resolving on GitHub** or **Fixed · not resolved on GitHub** with the error. A running security scan shows verified fixes as **Fixed · awaiting scan close**.
- The **Inbox** has a status strip: **Needs review**, **Running now** and **Security attention**. The **Repositories** page is a board with open pull requests, 30-day review and finding totals, a review activity chart and security grades.
- Icon-only buttons show their label in a tooltip, also when they are disabled. Repository settings and **Organization settings** ask before you leave with unsaved changes. The browser tab title follows the page. Removing a registered MCP client needs confirmation. Controls and panels share one surface style.
- API additions: `PUT /api/v1/repositories/{id}/review-rules` accepts a batch of 1 to 30 rule changes, saved completely or not at all (browser administrator sessions only). Review run findings add `resolution_state` and `resolution_error`. Candidate lists can return `status: "found"` rows during analysis. Security findings accept and return the `fixing` outcome, also through MCP `security_list_findings`.

### Upgrade

Back up PostgreSQL and `CM_ENCRYPTION_KEY`. Drain review, chat and graph work before you replace the workers. Download `compose.yaml` and `manage.py` from the v0.1.7 GitHub Release into your existing Compose project. Keep its `.env` and volumes. Run `docker compose pull` followed by `docker compose up -d --wait --remove-orphans`.

There are no migrations and no new environment variables since v0.1.6. The first incremental review after the upgrade analyzes all eligible files, because the Engine version is part of the comparison.

For Coolify, `compose.coolify.yaml` selects `codemortis/code-mortis:0.1.7`. Redeploy the existing resource after the image is published. [Coolify deployment instructions](https://github.com/code-mortis/code-mortis#deploy-with-coolify)

## 0.1.6

- Administrators set organization defaults in **Organization settings**: the AI connection and model, pull request review behavior, security scan defaults and the chat default. New repositories copy these defaults when they are first synchronized, and their reviews stay off until an administrator turns them on. **Apply to existing repositories** shows a preview first. It skips repositories without GitHub write access, and enabled repositories must keep a usable model. A connection that an organization default uses cannot be deleted.
- Organization AI path exclusions and project context add to each repository's own values. They apply to reviews, summaries, chat, background drafts and the Code Graph. Repository settings show the organization values that also apply. A repository transferred to another organization takes its new organization's values at the next synchronization.
- Organizations have their own **Custom rules**. Reviews apply workspace, organization and repository rules in that order, and rule previews label the source of each rule. Organization rules target glob paths only.
- Administrators can set an optional monthly token budget for an organization in **Organization settings → Budget**. Administrators get an inbox warning at 80% and at 100% of the budget each month. The budget never stops reviews, scans or chat.
- The App bundles [Mortis Engine 0.1.11](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.11). Code Graph uses the Mortis Engine extractor. Python imports of unique local modules from the repository root and package roots now resolve as `absolute_path` edges. One invalid fact fails only its own file. Tree-sitter moves to 0.27 with updated C# and PHP grammars. Every enabled repository indexes again after the upgrade. Until then, review graph context is omitted and the repository status shows the index as stale.
- Reviews, security scans, chat and the graph use the Mortis Engine list of mandatory exclusions. It also excludes key files with other suffixes, such as `server.key.bak`, `.in` templates of excluded files, and directories such as `.codereview/`. Program source such as `src/api.key.ts` and files under folders such as `.github/actions/code-review/` stay eligible. The file policy version changes from 2 to 4.
- A provider failure with unknown token usage now blocks queued AI work only when a token limit could be exceeded. Before, one such failure stopped every queued task, retry and follow-up round, even without a limit.
- Reviews ask the model to repair an invalid result up to two times. When the model still does not return a valid result, the run page names the model and suggests another model. Each failed file shows a plain reason, such as a timeout or a connection failure.
- The workspace repository picker is easier to scan. Tinted light surfaces and search menus render without extra backgrounds.
- Worker logs name the low-level cause of AI provider and GitHub transport failures, without response text. Finished maintenance jobs older than seven days are deleted, unless saved work refers to them.

### Upgrade

Back up PostgreSQL and `CM_ENCRYPTION_KEY`. Drain review, chat and graph work before you replace the workers. Download `compose.yaml` and `manage.py` from the v0.1.6 GitHub Release into your existing Compose project. Keep its `.env` and volumes. Run `docker compose pull` followed by `docker compose up -d --wait --remove-orphans`.

The migrations from v0.1.5 add the organization settings, context, custom rules and budget tables and columns, and an index on AI attempt start times. They do not change existing repository settings. There are no new environment variables.

The file policy version is part of each saved plan, chat and graph:

- A review that is interrupted and resumes after the upgrade stops with "The original analysis scope or execution settings changed". Its saved results stay. Start a new review.
- Saved repository chats are hidden after the upgrade, because they were made under the previous exclusions. They stay in the database. Chat turns that are running stop.
- Every repository with Code Graph enabled indexes again. Until then, review graph context is omitted.

For Coolify, `compose.coolify.yaml` selects `codemortis/code-mortis:0.1.6`. Redeploy the existing resource after the image is published. [Coolify deployment instructions](https://github.com/code-mortis/code-mortis#deploy-with-coolify)

## 0.1.5

- Ask questions about a repository in **Repository chat**. Each chat is private to the person who started it and reads code, findings, and the optional Code Graph at the commit it recorded. A chat can also focus on the changes in a pull request or branch. Answers stream as they are written, cite their sources, link to findings, and can include saved documents, charts, and diagrams. Choose the model and reasoning effort for each message.
- Administrators enable chat and set its connection, model, and limits per repository in **Settings → Chat**. Chat is off for repositories that existed before this release and on by default for repositories added later.
- Chats run on a dedicated `chat-worker` service, so they do not delay PR summaries. The worker runs four chats at a time (`CM_CHAT_CONCURRENCY`), with at most two for each repository. The sync worker also runs the chat dispatcher.
- Repository pages share one layout: a status strip under the title with each action beside its state, labelled actions, and soft panels for lists and settings. **Regenerate summary** moves from Overview to **Settings → Context** and fills a draft that waits for **Save**.
- Security scans finish as completed when every stage ran and only a proposed finding needs more verification. A retry rechecks those proposals. An assessment interrupted during a history recheck resumes without overwriting findings. A verified recurrence reopens a closed GitHub issue.
- Analytics groups finding category variants under one key. Saved findings keep their original values.
- Status colors, severity charts, and light and dark surfaces have more consistent contrast.

### Upgrade

Back up PostgreSQL and `CM_ENCRYPTION_KEY`. Download `compose.yaml` and `manage.py` from the v0.1.5 GitHub Release into your existing Compose project. Keep its `.env` and volumes. Run `docker compose pull` followed by `docker compose up -d --wait --remove-orphans`. The new `chat-worker` service starts with the stack.

The migrations from v0.1.4 add the repository chat tables and the `chat_settings` column, keep chat off for existing repositories, and mark historical scans complete when only a proposal verdict was inconclusive. To change chat concurrency, set `CM_CHAT_CONCURRENCY` in `.env` so the worker and the dispatcher use the same value.

For Coolify, `compose.coolify.yaml` selects `codemortis/code-mortis:0.1.5`. Redeploy the existing resource after the image is published. The Coolify overlay already includes the `chat-worker` service and its health check. [Coolify deployment instructions](https://github.com/code-mortis/code-mortis#deploy-with-coolify)

## 0.1.4

- MCP clients can read three workflow guides, one each for PR reviews, security findings, and code graph change impact. Clients that support MCP Tasks can follow reviews, scans, and repository background drafts after reconnecting. Clients that support elicitation can prompt for a scan connection or a triage reason, or open the issue approval page.
- Native MCP clients such as Claude Code can complete OAuth with a temporary loopback callback port. OAuth discovery stays available when all MCP request slots are busy.
- Reviews and security scans redact GitHub App installation tokens from source context and findings. Redaction preserves empty lines in multiline credentials so line references stay accurate.
- The App bundles [Mortis Engine 0.1.9](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.9). Security scans check dependency coverage by directory and package ecosystem. A dependency finding stays open if the affected package may have moved to another directory.
- The review stage card shows elapsed time, reused and failed file counts, and token usage. The run header shows GitHub publication and check status.
- The Coolify scheduler health check recognizes schedule updates in SQLite’s write-ahead log.

### Upgrade

If you use MCP on v0.1.2 or earlier, let pending MCP jobs finish before upgrading. The v0.1.3 migration cancels unfinished work authorized by old grants. After upgrading, enable MCP and its tool groups again and authorize each client at `/mcp`.

Back up PostgreSQL and `CM_ENCRYPTION_KEY`. Download `compose.yaml` and `manage.py` from the v0.1.4 GitHub Release into your existing Compose project. Keep its `.env` and volumes. Run `docker compose pull` followed by `docker compose up -d --wait --remove-orphans`. The migration from v0.1.3 adds the `mcp_tasks` table and keeps existing MCP grants.

The first automatic incremental review after upgrading rechecks eligible files within the configured limits. For Coolify, select `codemortis/code-mortis:0.1.4` after publication and redeploy the existing resource. [Coolify deployment instructions](https://github.com/code-mortis/code-mortis#deploy-with-coolify)

## 0.1.3

- Connect a Streamable HTTP client to `/mcp` for reviews, security, indexed code, and optional management. Choose permissions and repository access for each tool group during browser authorization. Clients can discover the available scopes automatically.
- MCP and OAuth setup requests use a dedicated database pool and concurrency limit per API process. The defaults are six database connections (`CM_MCP_DB_POOL_SIZE`) and two concurrent requests (`CM_MCP_MAX_CONCURRENT_REQUESTS`). Requests over the concurrency limit receive HTTP 429 with `Retry-After: 2`.
- The App bundles [Mortis Engine 0.1.8](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.8). The first automatic incremental review after upgrading rechecks eligible files within the configured limits to establish a new baseline.

### Upgrade

**If you need the results of pending MCP jobs, wait for them to finish before upgrading.** The migration turns MCP off, expires pending legacy authorizations, revokes the old grants, and cancels unfinished work authorized by those grants. After upgrading, enable MCP and the desired tool groups in **Settings → MCP access**. Replace the old client entries for `/mcp/reviews`, `/mcp/security`, and `/mcp/code` with one connection to `/mcp` and authorize it in the browser.

Back up PostgreSQL and `CM_ENCRYPTION_KEY`. Download `compose.yaml` and `manage.py` from the v0.1.3 GitHub Release into your existing Compose project, keeping its `.env` and volumes. Run `docker compose pull` followed by `docker compose up -d --wait --remove-orphans`. The release image is `docker.io/codemortis/code-mortis:0.1.3` for Linux `amd64` and `arm64`.

For Coolify, select the v0.1.3 image in `compose.coolify.yaml` after publication and redeploy the existing resource. [Coolify deployment instructions](https://github.com/code-mortis/code-mortis#deploy-with-coolify)

## 0.1.2

- PR summary comments stay pending while Code Mortis retries temporary GitHub server errors. If all five sync attempts fail, the App shows the error.
- The repository list, PR inbox, analytics, and security findings use fewer database queries or smaller parameter lists when loading large result sets.
- Coolify now checks each worker and the scheduler. The sync worker's health check covers both repository sync and Code Graph indexing.
- The App bundles [Mortis Engine 0.1.7](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.7) and preserves line references when resuming saved review plans. The first automatic incremental review after upgrading analyzes eligible files within the configured limits to establish a new baseline.

### Upgrade

Back up PostgreSQL and `CM_ENCRYPTION_KEY`. Download `compose.yaml` and `manage.py` from the v0.1.2 GitHub Release into your existing Compose project, keeping its `.env` and volumes. Run `docker compose pull` followed by `docker compose up -d --wait --remove-orphans`. The migration adds an index for publishing review findings. The release image is `docker.io/codemortis/code-mortis:0.1.2` for Linux `amd64` and `arm64`.

For Coolify, select the v0.1.2 image in `compose.coolify.yaml` after publication and redeploy the existing resource. [Coolify deployment instructions](https://github.com/code-mortis/code-mortis#deploy-with-coolify)

## 0.1.1

- Configure browser Sentry reporting with `CM_SENTRY_FRONTEND_DSN` in the running App. Recreate the API container after changing it. The same image can be used across deployments with different Sentry settings.
- Code Graph refreshes back off and retry when GitHub rate-limits requests or returns a temporary server error. The graph status now distinguishes those failures from revoked repository access. GitHub App token exchanges and PR review-thread lookups also retry temporary server errors.
- Bundle [Mortis Engine 0.1.6](https://github.com/code-mortis/mortis-engine/releases/tag/v0.1.6). The first automatic incremental review after upgrading analyzes all eligible files within the configured limits to establish a new baseline.
- Coolify deployments use the published App image for the API, migrations, workers, and scheduler.

### Upgrade

Download `compose.yaml` and `manage.py` from the v0.1.1 GitHub Release. Back up PostgreSQL and `CM_ENCRYPTION_KEY`, replace both files in your existing Compose project, and keep its `.env` and volumes. Run `docker compose pull` and `docker compose up -d --wait --remove-orphans`. The release image is `docker.io/codemortis/code-mortis:0.1.1` for Linux `amd64` and `arm64`.

For Coolify, use the [README instructions](https://github.com/code-mortis/code-mortis#deploy-with-coolify) and select the v0.1.1 image in your deployment overlay after it is published.

## 0.1.0

First stable release of the self-hosted Code Mortis App.

- Review GitHub pull requests on demand or automatically with your own GitHub App. Get inline comments, a check for each run, and a saved record of findings and file coverage. Opt in to incremental automatic reviews to reuse compatible coverage for unchanged files.
- Scan a pinned commit from the default branch with Mortis Engine and Trivy. Review dependency, secret, and configuration findings alongside AI findings. Triage findings, inspect coverage, and download Markdown or JSON reports.
- Navigate PR diffs and saved summaries, define repository review rules, and follow findings through subsequent commits. Track activity and model usage in the workspace.
- Enable Code Graph per repository to explore indexed imports and give reviews context from a matching revision. The graph worker and parser ship in the App image.
- Connect agents to scoped MCP endpoints for reviews, security, and indexed code. Use personal tokens and the Noodle collection for REST API access.
- Configure shared AI connections for OpenAI-compatible APIs, Anthropic, or Amazon Bedrock. This version bundles Mortis Engine 0.1.5 and Trivy 0.76.0.

### Install

Download `compose.yaml` and `manage.py` from the v0.1.0 GitHub Release. The Compose file uses `docker.io/codemortis/code-mortis:0.1.0` for Linux `amd64` and `arm64`. Follow the [deployment guide](https://codemortis.dev/docs/app/deployment/) to configure HTTPS, GitHub, and your AI connection.

If you already run a source deployment, back up PostgreSQL and the encryption key. Keep the existing `.env` and volumes when replacing the Compose file. The migration service applies schema upgrades on startup. Use `--remove-orphans` with `docker compose up` to remove the retired standalone graph containers.
