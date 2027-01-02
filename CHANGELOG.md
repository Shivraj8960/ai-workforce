# Changelog

## Unreleased

- New default AI models: several old ones are or soon will be switched off by their providers
  (OpenAI's `gpt-4o-mini` on January 14, 2027). NVIDIA has no default any more; set `NIM_MODEL`.
- Fixed: every current OpenAI model refused our requests, for tasks and for screenshots.
- Models that think first get room for it, so that answers are not cut off.
  `NEX_AI_THINKING_EFFORT` sets how much they think.
- Fixed: with a real AI model every PDF was refused in review, because the reviewer saw the
  Markdown source and did not know that the server makes the PDF. It now knows, and is told
  how many pages the PDF has.
- Fixed: employees got notes of earlier, unrelated work with every task. Such notes are now
  used only when they are about the same topic. The knowledge search looked only at the first
  twelve words, most of them the planner's own; it now uses the customer's words.
- Tasks that deliver a file get most of the token budget, because they are reviewed and corrected.
- Fixed: a job failed when the Reviewer's answer was not exactly in the expected form. Small
  differences are accepted now, and an answer that cannot be read is asked for once more.
- PDF files are made with an installed Google Chrome when the system does not let the own
  browser start, as on an Ubuntu desktop.
- Fixed: employees took file names of earlier jobs for those of the current one.
- Much faster pages while many customers work: with 30 customers at work the status page
  answers in 9 ms instead of 219 ms. The server keeps its database connections open, writers
  take turns, and the live view of a job no longer holds up other requests.
- New `deploy/load_test.py` lets many customers work at the same time and takes and restores a
  backup in between. Results are in `docs/cloud-launch-package.md`.
- The daily backup keeps the newest 14 snapshots on the server instead of all of them, which
  would have filled the disk. Install the changed unit `nex-ai-backup.service`, and
  `offsite.conf` if you use it.
- The example settings now pass the check before the start: 127.0.0.1 was missing in
  `NEX_TRUSTED_HOSTS`.
- A used-up daily limit or credit at the AI provider is told apart from a short limit: the task
  stops at once and says so, instead of waiting and trying again.
- Failed tasks show the reason right on their card. A task that could not start names the
  task it was waiting for.
- Tasks wait and go on when an AI provider asks to slow down or has a problem of its own,
  instead of failing. Requests that a provider refused no longer use up the token budget. A
  provider that is paused after several failures is no longer reported as a missing model. A retired
  model is named as the reason, and no longer keeps the fallback from being used.
- Security: a browser window that leaves the websites of a plan is closed, and the page
  is checked again before an approved list of steps goes on in an open window.
- Security: the approval view says when a step names a button or field by a hidden
  test ID or CSS selector instead of a name that is visible on the page.
- Security: clients in `NEX_APP_OAUTH_CLIENTS` are used only for the apps that NEX AI
  lists. Another address can no longer ask for a sign-in in the operator's name.
- The Computer Agent can work inside a workflow. The customer chooses a paired
  computer and the websites for the job. The agent writes an exact list of browser
  steps, and nothing happens until the customer approves that list. After every
  step the page is checked. At the first surprise the run stops, and the agent looks
  at the page and asks for approval of a new list. A step with an unknown outcome
  is never repeated.
- Customers can sign in to a website themselves on their own computer
  (`python -m local_agent sign-in URL`) and choose for each job whether the Computer
  Agent may use that sign-in. It is kept for 30 days on that computer only, encrypted
  when the system has a keyring, and never sent to NEX AI. Removing the computer
  deletes it.
- Steps that worked can be saved as a recording and used again in another job, with
  other addresses and texts if needed.
- While approving steps, customers can choose not to be asked again for 30 days, for
  one exact list or for lists that only look at pages. Lists that send a form always
  ask. Rules are listed and can be deleted under Approvals.
- Claude can read screenshots for the Computer Agent, as a second provider beside
  OpenAI (`NEX_VISION_PROVIDER=anthropic`). Redaction boxes are required as before.
  Analysis may now take up to 50 seconds instead of 20. Update Local Agents as well.
- The Local Agent supports Windows: browser work, saved sign-ins, files, opening Firefox,
  Chrome or LibreOffice, and desktop control. On macOS the same works except desktop
  control. Windows was tested in Wine and macOS not at all so far; a new workflow job
  runs the tests on both.
- Fixed: the Local Agent never told NEX AI that it can control a browser, so no job could
  use one on a real computer. Update the Local Agent to get this.
- Fixed: an error or a strange answer from a vision provider could end in an internal
  server error. It is now a failed capture, and nothing is stored.
- New customers see a guide on the dashboard, from choosing a model to downloading the first
  finished file, with three examples to begin with. It also says before the first plan when
  the AI models need a setting, such as permission to send texts to an outside provider.
  Until now that showed only after an approved plan had failed.
- The server writes its log as one JSON object per line, without texts of customers or errors.
  Every answer has a reference, which customers see when something fails on the server.
- Errors that were hidden so far are recorded. Platform administrators see them under Account,
  and `NEX_ALERT_EMAIL` gets an email about new ones.
- **Scores for AI employees**: customers rate finished work as good or not good. Each employee gets a
  score from these ratings, finished work, and work that the Reviewer accepted the first time.
  There is no score before five jobs in 90 days, and outages do not count against an employee.
- **Plan builder**: customers can change a plan before they approve it by dragging steps, employees
  and connections, with the mouse, a finger or the keyboard. The server checks every saved plan as
  before, and it still needs approval. A plan that changed in another window is not overwritten.
- Fixed: labels and messages of many forms were hardly readable in the light theme.
- **Help** lets customers ask the operator and read the answers in the app. Emails only say that
  there is news.
- **Platform** shows platform administrators the use of the whole platform, failing AI providers,
  unusual activity, requests for help, and the state of one account. It never shows what customers
  wrote or stored, and never blocks anybody by itself.
- The operator can publish a privacy policy and terms (`NEX_LEGAL_DIR`), with drafts in
  `deploy/legal`. New customers accept them, and everybody is asked again after a change.
- Fixed: the Local Agent in a release package lacked five of its files and could not start.
- Fixed: in the light theme, the text of a green button could not be read under the mouse.
- Customers can download all their data as a ZIP file under Account, without passwords and
  keys.
- Customers can delete their account for good. Everything they stored is erased and
  overwritten, and only payment records stay, without name and address. Platform
  administrators can do the same for a deactivated account.
- Deleted content is overwritten in the database file from now on.
- AI spending can be limited for each customer and month. Customers set their own limit
  under AI Models, and the operator can set one for calls with the operator's keys
  (`NEX_AI_MONTHLY_LIMIT_USD`, or for one customer under Account). Every AI call counts,
  the billing contacts are warned at 80 percent, and work stops before a call would pass
  the limit. Without a limit nothing changes.
- Team members can share projects, employees and files with each other. Teammates can look,
  download and make their own copy, and never change the original. Members can leave a team.
- Customers can protect their account with two-step sign-in: a code from an authenticator
  app, and recovery codes for a lost phone. The operator can turn it off for a customer.
  This adds the package `segno`, which draws the QR code.
- Customers get an email when their work is finished, has failed or waits for their
  approval. They can turn these emails off under Account. This starts with the upgrade for
  every confirmed address when a mail server is configured.
- Added SQLite schema revisions 19 (recordings and rules), 20 (account deletion), 21
  (AI spending), 22 (emails about work), 23 (two-step sign-in), 24 (team
  sharing), 25 (accepted terms), 26 (requests for help) and
  27 (ratings). They need the documented offline migration.
- Fixed: the Workforce page redrew the chosen workflow every three seconds, which
  threw away edits to the plan and emptied the list of recent events. Returning to
  the page quickly could also show the workflow that was chosen before.
- Fixed desktop control on real screens, found by new tests with a real X session
  and the real Wayland portal: dragging, focusing a window and typing text never
  worked on X11; a mouse action at the pointer's current place failed after four
  seconds; window titles with accents or other scripts were garbled; small scroll
  amounts did nothing; and no mouse or keyboard action worked on Wayland. Typing now
  stops when the focus moves to another field.
- Added SQLite schema revision 18 for these step lists. It needs the documented
  offline migration.
- Fixed: reading a long page in Hindi or another script that needs several bytes
  for each letter was reported as a failed action.
- Fixed: a workflow task that could not start, for example because its token
  budget was used up, was picked again and again and held up all other workflows.
- Added HubSpot CRM and WhatsApp Business to the connected apps. HubSpot works with
  the browser sign-in after the operator registered a connector. WhatsApp sends
  approved text templates and answers through Meta's Cloud API. The customer approves
  the complete text, and it is compared with the template again before sending.
- Added automations: a workflow that completed once can be repeated on a schedule
  or started by another system, such as n8n, with a key of its own. Each run asks
  for approval, unless the customer approved that exact plan for every run.
- Added SQLite schema revision 17 for automations. It needs the documented
  offline migration.
- Added connected apps (`NEX_APP_CONNECTIONS`, off by default) through the Model
  Context Protocol, with entries for Gmail, Google Calendar, Sheets, Drive, Docs
  and GitHub. Customers sign in with the browser or a token and decide for each
  tool whether employees may use it. Every other change waits in the approval
  center with its exact content and is sent once.
- Added SQLite schema revision 16 for connected apps. It needs the documented
  offline migration.
- Added an optional, isolated code runner (`NEX_CODE_RUNNER`, off by default).
  Tests in ZIP projects run in a container without network before delivery,
  failures return to the Developer, and the file list shows the outcome.
  Analyst, Developer and QA get a `run_code` tool. The backend itself never
  runs generated code and needs no Docker access.
- A replan now changes the plan. A task that timed out, was cut off or kept
  asking for tools gets a preparatory step and is retried with the reason.
  Customers may add reading and thinking tasks to a replan, and an enabled model
  planner may propose the steps. Everything still needs a new approval.
- A replan shares only the tokens and cost that are left, and is refused when
  the budget is used up.
- Project Manager, Developer, Marketer and Sales can give a small subtask to a
  colleague with `ask_colleague`. It is paid from their own task's budget.
- Requests accept PDF and Word (.docx) attachments, and files may be up to
  10 MiB. Scanned, password-protected and damaged files are refused with the
  reason before a plan is made. Documents are read in a separate process with
  memory, CPU and time limits.
- Employees can read the rest of a long attachment, or search it for words,
  with the read-only `read_attachment` tool. It reaches only the files attached
  to that request and follows the external sharing setting.
- Added SQLite schema revision 15 for the larger files. It needs the documented
  offline migration. `NEX_MAX_UPLOAD_BYTES` now defaults to 15 MiB; raise it in
  existing deployments that set it lower.
- Added five built-in employees: Developer, QA Engineer, Project Manager,
  Marketer and Sales. Plans give them matching work. Websites, scripts and apps
  are now written by the Developer, and an app without a stated format is
  delivered as a ZIP project.
- Added SQLite schema revision 14, which gives existing workspaces the new
  employees and keeps customer-made ones unchanged. It needs the documented
  offline migration.
- Employee names and some labels are readable again in the light theme.
- Agents can use read-only tools while they work: web search, page reading,
  arithmetic and statistics. The plan lists them, and approving it grants them.
  Calls are budgeted, recorded, and limited to addresses the agent was shown.
- Added optional web search through Tavily or Brave (`NEX_SEARCH_PROVIDER`,
  `NEX_SEARCH_API_KEY`).
- Tasks that write files or use tools get up to five agent timeouts in total,
  and a provider request may take 90 seconds by default instead of 30.
- A reply cut off at the model's output limit is explained as such.
- A slow website can no longer hold a worker: page requests have a total limit.
- Workflow files now contain only the deliverable; internal agent handoff notes
  stay in the task record.
- PDF, JSON and ZIP deliverables work. PDFs are rendered from reviewed Markdown
  and archives are built on the server. Format faults return to the author with
  the reason.
- Added HTML deliverables and SQLite schema revision 13, which allows the
  format. Existing databases need the documented offline migration.
- Final review works before a model has passed the structured-output evaluation,
  and a missing model is explained instead of reported as a provider failure.
- Tasks share the approved token budget, so long drafts can still be reviewed.
- Model-written plans that break a workspace rule fall back to the rules planner.
- Added `markdown-it-py` (with `mdurl`) to the locked runtime.
- Added synthetic-only Stripe/Razorpay billing orchestration, verified webhook
  normalization, idempotent checkout/refund/subscription lifecycle handling,
  administrator refund review, and provider-operation state history. Live
  payment processing remains disabled; synthetic transports make no network
  requests.
- Added SQLite schema revision 12, an append-only provider-operation event
  ledger with tenant-scoped references and a zero-network-attempt constraint.
- Expanded billing customer/admin surfaces and synthetic backend, concurrency,
  security, migration, and browser regressions.

## v1.0.0-rc.1 — 2026-12-15

Initial release-candidate preparation for the NEX AI 1.0 line. This candidate
consolidates the ten completed development milestones; details and limitations
are in the [release notes](docs/releases/v1.0.0-rc.1.md).

- Added customer-session authentication, tenant-scoped workspace and workforce
  APIs, reviewable workflows, and owner-scoped deliverables.
- Added a separately paired Local Agent with device credentials, capability
  grants, approval gates, bounded browser/file/desktop operations, and
  revocation.
- Added model-provider registry, encrypted customer credential support,
  opt-in discovery/evaluation, knowledge ingestion and retrieval, and
  owner-scoped usage records.
- Added organization, plan, credit, invoice, and billing administration
  surfaces. Paid-plan actions are disabled in the customer UI while payment
  processing is unavailable; online payment processing remains disabled.
- Added SQLite schema revision 10 and offline backup, verification, migration,
  restore, and historical rollback tooling.
- Added HTTPS/Nginx and systemd deployment templates, isolated staging
  verification, dependency constraints, and CI regression coverage.
- Hardened secret/configuration validation, API credential boundaries,
  tenant isolation, upload and WebSocket limits, and graceful shutdown.

### Release-candidate verification

- Backend: 314 passed, plus 4 subtests.
- Local Agent: 46 passed, plus 7 subtests.
- Frontend: 8 passed.
- Isolated local staging: 30 checks passed.
- `pip-audit`: no known vulnerabilities in the isolated test environment or
  declared backend and Local Agent dependencies.

No test skips were reported in the recorded suites. Remote CI, external
provider verification, production deployment, and live database migration were
not performed.
