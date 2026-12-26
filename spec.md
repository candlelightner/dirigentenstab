# Dirigentenstab V1 product specification

Based on the owner's requirements interview. This describes intended behavior,
not a claim that the current implementation already provides it. Where the
existing README, code, or previous audit conflicts with these decisions, this
specification defines the product intent. Implementation is not authorized by
the creation of this document.

## Purpose

A central hierarchical agent hub for managing VMs without requiring the owner
to configure infrastructure permissions manually. The owner gives instructions
in ordinary language; agents carry them out autonomously within their actual
rights. The GUI also permits manual administration.

The hierarchy defines administrative scope, not a chain for distributing tasks.
Only the human owner assigns work. A parent can administer resources in its
descendants' scope itself; it does not hand tasks to child agents.

V1 is built around one human owner, the CloudStack root administrator, who is
authenticated through the existing CloudStack administrator login. The hub also
admits any other CloudStack root or domain administrator account (CloudStack
account types 1 and 2); a user of any other type is refused. Each such human has
a separate set of conversations (keyed by their CloudStack user) and sees only
the part of the hierarchy in the domains CloudStack makes visible to them, so a
domain administrator works inside their own domain subtree. Subgroup
administrators are agents, not additional human users. There is no new hub
account or registration system; roles come solely from CloudStack.

## Hierarchy and infrastructure permissions

- Retain a main admin agent and clearly defined CloudStack subgroup domains.
- Provide a separate Global Admin above the existing sidebar hierarchy, with its
  own dedicated native CloudStack root administrator account and encrypted key.
  Preserve Main Agent, its domain hierarchy, configuration and conversations.
  Only a human root administrator can open/configure Global Admin; domain
  administrators and other agents cannot access it. Global Admin uses the same agent settings and starts
  with all central providers, MCP servers/tools and owner SSH access enabled.
  Explicit selections persist on subsequent setup. Main Agent's inherited
  external-service settings remain independent; new Global Admin subgroups
  inherit Global Admin's settings. Native root authority permits administering
  CloudStack-wide resources, including public service offerings.
- Creating a subgroup also creates its admin agent, visible in the hub hierarchy.
- The sidebar tree shows by default only the domains that contain this hub's
  agents plus their ancestors; other visible CloudStack domains (another hub's
  tree, plain domains) are hidden. A "Show all domains" switch in the sidebar
  header shows every domain CloudStack makes visible to the human again; the
  choice is remembered per browser with the other sidebar view choices.
- The sidebar tree remembers which nodes the owner expanded (per browser, with
  the other sidebar view choices); refreshes and view changes keep them, and
  saved keys of nodes CloudStack no longer lists are dropped. Before the owner
  first toggles a node, the VMs, Workspaces and Skills views open expanded and
  Agents opens collapsed. While a search filter is active every node is
  expanded; clearing it restores the saved set.
- A compact sort select orders siblings: Name (default), Recent activity
  (latest conversation activity per agent), Attention first (blocked, then
  unread), or VM state (running VMs first). It reuses the activity data behind
  the attention markers and is remembered like the other view choices. Global
  Admin stays on top; domains rank with their best descendant, then by name.
- The hierarchy refreshes every 60 seconds while the page is visible, without
  changing selection, expansion, or search filter, and without extending the
  session. The status line reads "CloudStack connected · updated N s ago", or
  "CloudStack unreachable · last ok N min ago" in the attention color.
- Selecting an agent-less domain opens its dialog with "Add agent here". It
  provisions an admin agent inside that existing domain (no new domain) using the
  human's own CloudStack session, as Global Admin provisioning does; the nearest
  ancestor domain's agent that the human can see is the parent whose provider,
  model, instructions and allowances it inherits. Global Admin's settings are not
  copied this way: directly below it, the new agent starts with the defaults and the
  first provider that all its ancestors allow, or none. Agents in different domains may
  have the same name. The action is disabled with a tooltip
  unless the human's native API catalogue offers `createAccount` and
  `registerUserKeys`; CloudStack still decides each call.
- An agent's ancestors are the agents of its CloudStack ancestor domains, read from
  CloudStack's own parent links. A domain that never had an agent is skipped and sets
  no rule; a revoked agent is not skipped but blocks every agent below it. Inside the
  Main Agent's domain the Main Agent is the last ancestor. Outside it, Global Admin is:
  a parent like any other for providers, MCP tools, secrets, the owner SSH key and
  escalations, and its identity verifies the ancestry. The Main Agent never
  manages or stands in for an agent outside its domain. Without Global Admin,
  "Add agent here" refuses such a domain before it creates anything and
  existing agents there stay blocked. Every level must be verified, and an
  ancestry that cannot be verified grants nothing.
- Agents may create subgroups autonomously by default, unless that capability
  has been disabled. Creation does not require a separate human approval.
- The owner can request a subgroup and its restrictions in ordinary language,
  for example a testing group limited to specified resources. The agent configures
  the corresponding native CloudStack domain/account permissions and quotas.
- Parents may administer their descendants' permissions within their own native
  authority. The owner can change permissions manually through the GUI or
  CloudStack. Both surfaces must reflect the same native authority.
- CloudStack domains, accounts, roles, and native quotas are the infrastructure
  permission authority. Do not introduce a duplicate hub API permission system
  or a separate local subgroup-creation gate that disagrees with CloudStack.
- Use the acting agent's own CloudStack identity. A denied action must not retry
  with a parent, main-admin, or platform credential to escalate its authority.
- Native permission changes govern subsequent actions; agent autonomy and
  system prompts do not override them.

## Owner-approved escalation

- Agents use native CloudStack operations through their own identity whenever
  permitted. When their current native permissions prevent a required action,
  `request_escalation` queues a short goal, a short explanation of that limitation,
  and the exact native command and parameters for the human owner's review.
  This covers arbitrary native actions, including registering a GPU profile
  (the `grantGpuPolicy` pseudo-command, below under vGPU support, requests GPU policy);
  it is not an offering-specific provisioning workflow.
- Every agent has this tool enabled by default. The owner or an ancestor can
  disable it; inherited disabling immediately blocks descendants while retaining
  their individual selections. This setting governs requesting assistance, not
  the agent's native CloudStack authority.
- A global platform setting limits open escalation requests per agent across all
  conversations, defaulting to three. Pending and applying requests occupy slots;
  repeated delivery of the same tool call does not consume another slot. Finished
  or dismissed requests release their slots. Enforce the count and insertion atomically.
- Requests are asynchronous. Agents finish other work before using `pause_work`
  if they need to wait. A request does not execute the command or pause the agent.
- Explicit approval executes only the reviewed command and unchanged parameters
  through the owner's current native platform-administrator session. Validate
  against that administrator's native API metadata; do not inject a domain or
  change the agent's persistent permissions. Reuse the existing native API
  execution and asynchronous-job handling. This path does not execute host
  commands or bypass the GPU controller for host-device operations.
- The owner's decision view shows the exact parameters that will run, including
  password, token and similar fields, with `userdata` decoded from base64 and
  labelled as decoded. Agent-facing results and logs keep these fields redacted.
  The visible-domain set used to list requests is cached per session for 30 seconds.
- Keep one durable queue. Migrate existing compute-offering requests as explicit
  `createServiceOffering` commands, preserving their parameters, decisions,
  results, history and notifications. Persist submitted asynchronous job IDs
  before waiting. An uncertain outcome must never silently replay a command.
- Deliver approved, failed and uncertain results to the originating agent once,
  after its current conversation finishes or pauses. A stopped conversation must
  not restart because a result arrived. Results are clearly identified system
  notifications, not owner-authored messages.
- Each decided request shows a centered note ("Escalation approved", "Escalation
  declined", or an applying, failed or uncertain variant) in the originating chat
  directly after that request's tool activity, not at the end. While the run is
  still marked running with a pending request of its own, the busy indicator reads
  "Waiting for your decision on an escalation request" instead of "Thinking…".
- Dismissal invokes no agent and changes no infrastructure. Its originating chat
  shows only a centered informational note. The top-right icon opens a compact
  list with Agent, Command and Age (`Any`, `> 1 h`, `> 24 h`) filters, a **Dismiss
  filtered** bulk action (shown when pending rows match and gated behind a
  confirmation naming the exact count), and each row's goal and reason on two
  ellipsized lines; selecting a request opens a separate full-text popup with the
  exact command and parameters. Approve and individual Dismiss controls appear
  only in that detail popup. Each row also names the agent, command and age; the
  detail popup has an "Open conversation" button that jumps to the originating
  agent and conversation. Pending requests pulse orange/red with a badge showing
  their count (hidden at zero); the idle icon is gray. The icon's tooltip names
  it (approvals, with the pending count), and the dialog it opens says in one
  line what it is for, for touch screens.

## Autonomous execution and conversations

- Work begins from the owner's message. There are no scheduled or recurring
  tasks in V1.
- Each agent supports multiple conversations. Conversations run independently,
  including simultaneous conversations belonging to the same agent. There is
  no one-task-per-agent serialization requirement.
- Tell the agent how many conversations are active for that agent. This is
  awareness, not a guarantee against conflicting operations on the same VM.
- Work continues when the browser closes or the owner selects another agent
  or conversation. Reopening the hub shows saved history and current status.
- The hub session is an idle timeout: signed-in activity renews it and it ends after `SESSION_SECONDS` (default one hour) without any. The browser cookie has no expiry of its own; the server-side session is the only authority. The hub keeps the owner's CloudStack login alive server-side while that session lasts (the background keepalive revalidates it but does not extend it) and never signs the owner out because CloudStack was briefly unreachable; only a definitive CloudStack rejection ends the session early.
  Revalidation is retried every 5 minutes and an unreachable CloudStack is tolerated for 15 minutes since the last success. Reloading during an outage shows a "CloudStack unreachable, retrying" page that retries on its own, never the sign-in page, and open VM consoles stay up within that window.
- Only passwords CloudStack rejects count against sign-in limits: 8 per client address per 15 minutes and 40 in
  total, never per user name, so nobody can lock out a chosen account. A CloudStack outage counts nothing. The
  sign-in page says which it was: wrong details, CloudStack unreachable, or too many attempts. Forwarded client
  addresses are believed only from the proxies in `FORWARDED_ALLOW_IPS`; without it, everyone behind a shared proxy
  address shares that address's limit.
- Signing out or expiration of a human's browser session does not stop accepted
  tasks. A valid human login authorizes submitting instructions; background work
  runs under the agent's own credentials and current native permissions, without
  requiring a live human session. This does not bypass revoked agent authority.
  Within runs, one answer of CloudStack about the domain tree is reused for up to
  5 seconds, only for the credentials that asked. It serves the checks before a
  model step and read-only tools. Every action that can change something, and the
  checks inside it, asks CloudStack again first, and every change the hub makes
  discards the answers. Failed answers are never kept. People, approvals and the MCP
  export always ask directly. The agents' own settings are never reused, so a
  disabled provider, server or tool still stops the next dispatch.
- Unfinished work survives an application restart and resumes without requiring
  the owner to press Continue. Explicitly stopped or agent-paused work must not
  be mistaken for work interrupted by a restart.
- There are no application-imposed task runtime, request-count, tool-call-count,
  or spending caps in V1. Work continues until completed, interrupted by the
  owner, or judged blocked by the agent. Native quotas, provider limits, and
  individual transport failures still exist; they are not artificial task budgets.
- Retain practical output bounds, network timeouts, and finite simultaneous
  request capacity. These protect the application and cause waiting or recoverable
  errors, not termination because an overall task budget expired. A guest command
  is never stopped for printing too much: the hub keeps the first 8 KiB and the last
  24 KiB across stdout and stderr, cuts the middle and says so in the result.
- A message sent while its conversation is running is queued, not interrupting (default; Settings
  switch **Queue messages while agent works**, per user, persisted like **Chat autoscroll**). The
  queue is stored encrypted per conversation, so it survives reloads, other tabs and restarts. When
  the run next finishes a tool call it appends all queued messages (text and images) as human
  messages to that model request; they are persisted with the run's messages and shown in the chat
  history in that position. Messages still queued when the run completes are sent together as one
  new instruction; after Stop, a failure or a pause they stay queued. Queued messages show above the
  composer as quiet items (text preview, image count) with **Send now** and a remove button; **Send now**
  is the interrupt-by-sending path: it removes the item, cancels the current execution, preserves its
  progress, and sends that message as the next instruction. With the switch off, every message sent
  to a running conversation interrupts it that way. Interruption never affects any other conversation.
  A message holds at most 32,768 characters, in the message field as on the server.
  Ctrl+Enter (Cmd+Enter on macOS) in the message field sends, like Send; plain
  Enter inserts a newline.
  The unsent message text is kept in the browser's localStorage per user and conversation (or per
  agent for a new conversation), saved about 500 ms after typing stops, restored when the
  conversation or agent opens, and cleared on send. Text only (image attachments are not kept), at
  most 64 KiB, drafts older than 30 days are dropped, and storage failures are ignored.
  After a short loss of connection the page catches up without a reload: it shows the current state, and
  text typed meanwhile stays in the message field.
- Each human and agent message shows a small quiet action row (visible on hover on desktop, always
  subtly visible on touch; reserved height, so no layout shift; on touch devices each of its buttons,
  the code copy button and the round icon buttons take at least 44x44 px, without a taller row): a relative time from the stored
  message timestamp (absolute local time as tooltip), **Copy** (raw text/markdown), **Edit** on the
  last human message only and **Retry** on the last message only when it is an agent reply. Edit only
  puts the text into the composer; the owner sends it normally (the normal send path, queued while the
  agent works unless the setting is off; history is not rewritten). Retry re-sends the preceding human message's text through that same
  send path (it appends a new human message; images are not re-sent) without touching the composer
  draft. Fenced code blocks get a copy button.
- Chat messages may carry images: an icon-only **Attach image** button, pasting an image into the
  message field (text paste is unchanged) or dropping files on the composer queues PNG, JPEG, GIF
  or WebP files as removable thumbnail chips, kept per draft and cleared after a successful send.
  The browser downscales an image whose long edge exceeds 1568 px (JPEG 0.85, PNG stays PNG unless
  still over 4 MiB; GIFs pass through) and uploads it over NiceGUI's HTTP upload, never the
  websocket. The hub never trusts the browser: at most 4 images per message, each at most 5 MiB,
  declared type allowed and confirmed by magic bytes; text may be empty only when an image is
  attached. Images are stored in the sealed conversation (secret redaction skips the base64
  payload), sent to the model as image parts (a non-vision model's provider error is shown like any
  run error), shown as thumbnails in the transcript that open larger in a dialog, and appear as an
  `[image]` placeholder in compaction input and the token estimate. An image-only conversation is
  titled `Image`.
- A failed model call is retried after timeouts, connection errors, HTTP 408, 429 (honouring
  `Retry-After`) and 5xx/overload answers, with growing jittered pauses for up to ten minutes; the
  chat shows the waiting state and Stop, Send now and configuration changes end the wait at once.
  Authentication, invalid requests and context-length errors are not retried. Completed tool calls
  are not run again and a cut-off reply is replaced. An unreachable model-list address alone does
  not fail a run: the last known list is used.
- A failed run states its reason in the conversation, also after a reload, with **Retry** and,
  when a setting is wrong, **Open settings**. The reason is redacted and never quotes provider
  response bodies or headers. Retry continues the same run without repeating the message or
  completed actions; a cut-off reply is replaced.
- Keep an explicit Stop control. It stops only the current conversation and
  preserves completed work. It does not stop the agent's other conversations.
- The owner can permanently delete a conversation of their own (including a read-only
  "MCP · label" log, which the next MCP call recreates empty) from "Delete conversation" in the
  Run details menu, after a confirmation naming it. Its history, runs, compaction data,
  seen-markers and escalation requests are removed; the audit log keeps a record. Deletion is
  refused while the conversation is running, queued, awaiting reconciliation or has pending
  escalation requests (a stopped or paused conversation can be deleted and is never resumed) ("Stop the conversation first" / "Resolve its pending escalations first").
  The UI then opens another remaining conversation or the new-conversation state; other browser
  sessions viewing it fall back the same way.
- The conversation selector shows each title with the relative date of its last
  activity (the latest run, else creation), pinned conversations first, then most
  recent first; typing in it filters by title. The Run details menu also offers
  "Rename" (title up to 80 characters), "Pin"/"Unpin" (a per-conversation `pinned`
  flag), "Export Markdown" and "Export JSON" (redacted transcript export with
  image placeholders and no base64 blobs), "Compact now" (manual on-demand
  compaction of earlier exchanges when idle), a collapsible "Compaction summary"
  viewer when a summary exists, and "Search messages", a server-side
  case-insensitive substring search over the signed-in human's own conversations
  with this agent or across all visible agents when "All visible agents" is
  checked (titles and message text, all conversations, decrypted in batches without blocking the
  hub, matches shown as they arrive with the number of conversations searched, stopped at 20
  results or when the query changes or the dialog closes); choosing a result opens that conversation (and
  switches agents when needed). An empty new conversation lists the agent's five
  most recent conversations as quick links; it never suggests prompts.
- The Run details menu also shows a compact trace built from the run's recorded events: the latest
  run's status, duration, total input/output tokens and pause or stop reason, then one row per model
  request (model, duration, tokens, error type) and per tool call (name, duration, error category),
  each with an ok/error icon; earlier runs of the conversation are listed under "Previous runs". Tool
  activity cards in the chat show the same duration and ok/error icon. Operation error logs go to
  stdout with timestamp, level and logger name; agent-correctable configuration errors log the
  redacted description at WARNING without frames, other failures log at ERROR with payload-free frames.
- An already-submitted remote operation may finish after interruption. Preserve
  enough operation state for the agent to establish the outcome before proceeding.
- After interruption, restart, or a lost response, the agent checks actual
  infrastructure state and reconciles what happened itself, then resumes. A lost
  response is not proof that a mutation failed. Do not make routine recovery
  depend on the owner running an administrator repair command.
- The hub itself resolves stale managed VM deployments (startup, every 5 minutes,
  and before refusing a new managed VM): it binds a unique usable VM, or closes
  the row when its job is finished or purged and no owned VM is live, or when a
  never-dispatched `prepared` row is older than 30 minutes with no matching VM.
  It only reads CloudStack and never creates, deletes or redeploys anything; an
  agent is never left blocked by such a row waiting for a human.
- Before refusing a new GPU operation, the controller reconciles saved GPU deployment
  receipts whose exact managed deployment is already rejected, retaining VM-absence
  and pending-job checks. Other unresolved receipts remain blockers; a blocked request
  is rejected before dispatch and identifies the existing receipt, without inventing
  a receipt for the new call. Agent GPU recovery honors explicit deployment abandonment
  through the same managed-deployment safety checks.
- If the outcome remains uncertain, the agent decides whether to investigate
  further, continue where possible, or pause and ask the owner. Do not impose a
  universal manual-review gate merely because an operation was interrupted.
- Within one run an identical creation (same VM, template or subgroup request) is not executed
  twice: the earlier result is returned, marked as repeated, saying that nothing new was created
  and that another one needs a different name.
- The runtime does not silently replay uncertain actions. Give the agent saved
  action details, known outcomes, and inspection tools so it can decide whether
  to retry, continue, or pause. Do not build a universal recovery framework for
  every possible SSH command or external service; agents handle those situations.
- `execution_state` stays within the tool output limit: running or uncertain actions and
  undecided escalations are always included, the latest entries in full, older ones as one
  line each, and a count states what was left out.
- A long conversation opens with its newest part: the last 60 blocks (message,
  tool card or notice). **Show earlier messages** above them, or scrolling to the
  top, adds the 60 before without moving what is on screen; what is loaded stays
  loaded while a run adds to it. Opening a conversation always shows its end;
  **Chat autoscroll** decides whether the view follows afterwards. A tool call and
  its result are one card, and its content is sent to the browser only when the
  card is opened. Choosing a message search result loads the conversation back to
  the oldest matching message and scrolls to it (a match of the title opens at the
  end). Export, Edit and Retry work on the whole history, loaded or not.
- Show completion, unread activity, and blocked/paused status in the hub: each
  conversation in the selector carries a compact running, queued, blocked/paused,
  or unread-output marker, and the sidebar tree marks agents with unread or
  blocked/paused conversations. The markers differ in shape, not only in colour
  (▶ running, ◷ queued, ‖ blocked or paused, ● unread), carry a tooltip and a
  text alternative, and a one-line legend at the foot of the sidebar tree names
  them. Opening a conversation marks it seen (tracked per
  human). A run waiting for one of the global run slots shows as Queued.
  "Runs at the same time" in **Platform settings → General** (1-32, default 4, effective at once)
  sets how many runs of all agents may use their model together. Slots are given in
  the order runs asked. A run keeps its slot across short tool calls, gives it back
  when a tool takes longer than 2 seconds (guest commands, CloudStack jobs) or its
  provider fails and it waits to retry, and takes one again before its next model
  step. Stop, Send now and configuration changes work while it waits. Up to four
  guest commands per slot run at once.
  The page title carries the unread count, e.g. `(2) Dirigentenstab`. An opt-in
  "Desktop notifications" switch in Settings (stored per browser in
  localStorage, asks for Notification permission when turned on) shows a Web
  Notification, only while the tab is hidden, when a run completes, fails, or
  pauses, or when the pending escalation count grows. It reuses the 1 s activity
  poll; each event notifies once, also across tabs. Clicking it focuses the tab
  and opens that conversation or the escalation dialog. While push notifications
  are on for the device, it leaves escalations to them. While the tab is hidden the
  poll redraws the progress of a running conversation only every 30 seconds; its
  end, notifications and marks do not wait, and a visible tab is current again at
  its next poll.
- Push notifications: a root administrator can switch on "Push notifications on
  this device" in Settings, per browser, and off again there; permission is
  requested only by that click. When an agent files an escalation request, each
  such device of the human who may decide it shows "<agent> needs your decision",
  also when locked and with the hub closed. The encrypted message contains the
  agent's displayed name and nothing else: no goal, reason, command, parameters or
  conversation title. Tapping it opens the approvals with that agent's newest
  pending request on top, after signing in if the session ended.
  - Web Push only (VAPID, RFC 8291), with a web app manifest and a service worker
    that shows and opens notifications and caches nothing. iPhone and iPad offer it
    only to the hub opened from the Home Screen; Settings says so.
  - Before sending, CloudStack is asked through Global Admin's identity whether the
    human is still an enabled root administrator and sees the agent's domain, so it
    works while no browser session is alive. Signing out does not switch it off;
    lost authority removes the human's subscriptions, and so does a push service
    answering that the subscription is gone (404/410) for that device.
  - Each request is announced at most once per device, also across restarts, never
    after it was decided and never for requests older than the switch. A push service
    that is unreachable, overloaded or failing is retried every minute for a day; an
    unclear outcome is not repeated. Messages expire after an hour, and a newer one
    for the same agent replaces the older. Sending never delays or fails a run.
  - At most 10 devices per human; the oldest gives way.
- Theme: a System (default) / Light / Dark choice in Settings, stored per browser
  in localStorage and applied before first paint (Quasar dark mode; System
  follows the browser's color scheme). The terminal stays black.

## Agent configuration and external services

**Configure** splits an agent's settings into the tabs **Model**, **Prompt**,
**Tools**, **Access**, **GPU** (only where GPU settings apply) and **Advanced**
(context compaction, shell image); **Platform settings** into **General**,
**Shells**, **Secrets**, **MCP** and **GPU** (only with a GPU controller). Each
dialog keeps **Cancel** and **Save** in view at all times, also above the phone's
virtual keyboard: only the tab content scrolls. One Save stores the settings of
all tabs, unsaved changes survive switching tabs, and a refused save switches to
the tab with the faulty field. Links into the settings open the tab concerned.

Keep per-agent model selection and system prompts. A new subgroup initially
inherits its parent's model/provider configuration, system prompt, and enabled
provider/MCP selections. The parent can narrow the enabled selections during
creation.

A person can export an agent's setup as one JSON file (share icon in the agent
menu) and start a new subgroup from such a file (**Import from file** in the
Create subgroup dialog). There is no agent tool for either.
- The file has a format name and version and contains only: name, prompt, custom
  skills in full, names of built-in skills, the two tool switches (escalation
  requests, owner SSH public key access), MCP servers by name with their tool
  names, model name and thinking level as hints, and the usual VM size as CPU,
  memory and disk numbers (the most common size among the VMs in the agent's own
  domain). It is built from this list of fields, and known keys, private addresses
  and ids of the installation inside the texts are replaced. The dialog shows
  the whole content before the download.
- Import is strict: a newer version, an unknown field, a file over 1 MiB or
  hidden characters are refused with a reason. It changes nothing by itself: it
  fills in the creation form, the person edits and confirms, and creation uses
  the ordinary checks, so ancestor limits hold exactly as when done by hand.
- A model, thinking level, tool, built-in skill or VM size that is missing here is
  listed and left at the default for a new subgroup. MCP servers are matched
  by name and never created. Existing skills and agents are never changed:
  a skill whose name is taken by other content is offered under a new name.
- An agent has no VM size setting, so an imported size is information; the
  person may add it to the new agent's prompt as one sentence.

The Main Agent and Global Admin start with a shipped default system prompt
(`DEFAULT_INSTRUCTIONS`): short sections on role and method, CloudStack footguns,
guests/escalations/retries, and safety/verification/reporting. It
is only an editable default: the owner, a parent, or the agent itself can change
or clear it. Beyond that editable prompt, the runtime
pins `TOOL_RULES` (trust boundaries, secrets and MCP-export placeholders,
ownership/delegation prohibition, execution/recovery, API/VM/shell semantics,
skill lock-down, plus conditional GPU request clauses) and supplies cache-friendly
environment state (`date_utc`, `app_version`, `agent`, `cloudstack`
domain/account/`zones`/`quotas` limits, `available_api_count`, dynamic
`tools`, `skills` metadata, `secret_names`, `owner_ssh_public_key`, active-conversation
count, pending/uncertain `Saved execution state`, and `Execution recovery`). The last three
change often, so they follow the history as a runtime note on the latest request (only when other
conversations are active or something is open; never saved in the history) to keep the provider's
prompt cache valid. With the Anthropic protocol the note stays at the request it was first sent with
for the rest of the run, because Claude's cache and thinking need everything already sent unchanged.
A migration upgrades untouched shipped defaults and leaves customized prompts untouched.

Throughout, "owner" means a human root administrator. Domain administrators sign
in with the same hub but have no platform-level authority: central provider/MCP
endpoints and credentials, platform settings (CloudStack dashboard link, summary
model, escalation request limit), GPU policy, the owner SSH public key,
escalation decisions, global skill approval, and Global Admin are root-only.
Each of those is refused for a domain administrator and for every agent identity.

| Setting or action | Human owner | Parent agent | Agent itself |
| --- | --- | --- | --- |
| Manage central provider/MCP endpoints and credentials | Yes | No | No |
| Select an agent's model/provider | Yes | Yes, within inherited access | No |
| Edit an agent's system prompt | Yes | Yes | Yes |
| Change enabled providers, MCP servers, or MCP tools | Yes | Yes, within its own effective allowance | No |

- Model providers and MCP connections are centrally managed, not separately
  recreated for every agent. Keep support for local models and the existing
  compatible provider protocols; do not require a commercial provider.
  Each provider has an optional **Request timeout (seconds)** (10–1800 s,
  default 60 s) applied across chat inference, compaction, title summary,
  peer-chat context summary, model discovery, and provider testing.
- A provider uses one of three protocols: OpenAI-compatible Chat Completions, OpenAI
  Responses, or Anthropic Messages (Claude's own API). For a new provider, a preset
  (OpenAI, Claude, OpenRouter, DeepInfra, DeepSeek, Groq, NanoGPT, Together AI,
  xAI, Ollama, llama.cpp, Other) fills in protocol and address
  only; both stay editable and saved providers are never changed. No model list is
  built in: models, context window, output limit and thinking levels come from the
  provider's model list. An existing provider that reaches Claude through the
  OpenAI-compatible address keeps working; switching its protocol is the owner's choice.
- With the Anthropic protocol, requests of agent runs mark the tools, the system prompt
  and the end of the history for Anthropic's prompt cache (5 minutes), so each step reads
  what the step before sent. Earlier thinking is sent back while it is valid. When the
  API refuses it because the conversation before it changed (compaction, changed prompt
  or tools), the request is repeated once without it; the archive keeps it. Thinking
  counts as output, so summary and title requests get 4,096 tokens more. Cache reads and
  writes are recorded per model request; the input count includes them.
- **Test tool calling** and **Discover models** name the cause of a failure in plain words
  (address, name, certificate, timeout, key, access, model, path or protocol, rate limit,
  credit) and quote the provider's own short message. The key and header values never appear.
- While no agent has a provider, a root administrator sees a short guide above the
  conversation: connect and test a model, give it to an agent, send the first message,
  optionally ask the agent for a first VM (the request is only written into the message
  field). It uses the existing dialogs, can be closed, and is gone once an agent has a provider
  and the page is reloaded.
- A provider may carry optional extra HTTP headers (root-admin only, under the
  provider dialog's Advanced settings), stored encrypted and sent on inference
  and model-catalogue requests to that provider only; redirects are never
  followed. Values may use `{{conversation_id}}` (the persisted conversation
  UUID; a fresh id for tests and discovery) and `{{app_version}}`. Names and
  values are validated, and authentication/transport headers such as
  `Authorization`, `Host`, `Cookie` and `Content-Length` are rejected. Saved
  values are never shown again; a blank value keeps the saved one. This is
  generic client identification, with no provider-specific behavior.
- Selecting a saved provider in the dialog shows small text rows for the last
  24 h and 7 d, computed when the dialog opens (in a thread, from runs updated
  within 7 d): model requests, errors and rate, failed-run diagnostics
  categories, median/p95 model latency and input/output tokens (and input read from
  the prompt cache, if any), taken from the
  `model_request` events of runs attributed to the provider recorded on each
  event (older events without one count for the agent's current provider). No budget or spend is shown: providers carry no
  configured budget.
- A root administrator can delete a model provider (in **Model providers**) or an
  MCP server (in an agent's **MCP tools**). Deletion is refused, naming the
  agents, while an enabled agent uses it directly: as its model or compaction
  provider, or with tools selected for an MCP server it has enabled. Allowances
  and leftover assignments do not block it. The confirmation names them, and
  deletion removes them together with the stored key, headers or token; a
  summary model using the provider is switched off. Runs that could use a deleted
  server are interrupted and resume without it. Deletion is audited.
- Revoking an agent disables it and deletes its CloudStack keys, but keeps its
  conversations. The human who owns them can still open, search and export them,
  read-only (no sending, retry, rename, pin, compaction or deletion), through the
  sidebar toggle **Revoked** and message search, under the same CloudStack domain
  check as before. Nothing restores the agent or its credentials. That includes
  Global Admin: `provision-global-admin` refuses once it was revoked, and agents
  outside the Main Agent's domain stay blocked.
- Per-agent configuration selects from the central catalog and enables or
  disables access. Parent agents cannot grant external-service access they do
  not themselves have.
- MCP connections autodetect their tools, support bearer tokens, and expose
  individual tool toggles as in the current implementation. Enabling a server
  does not eliminate the individual tool selections.
- Disabling a provider, server, or tool at an ancestor makes it unavailable to
  every descendant immediately for subsequent dispatches. Preserve descendants'
  selections so access can return when the ancestor enables it again.
- Named secrets (for example `gh` tokens or dev-VM API keys) are set write-only
  by the human owner in Platform settings: a value can be replaced or deleted,
  never shown again, and is sealed with the master key. Agents see granted
  names only. Grants follow the same strict ancestor inheritance as providers
  and MCP servers, except that an unset selection grants nothing. The hub
  injects values at execution time through exactly three sinks: `{{secret:NAME}}`
  placeholders in the `env` of `run_vm_command`, `write_vm_secret_file`
  (mode 600 file on an enrolled VM), and the agent's shell container (see Agent
  shells): every granted secret becomes an environment variable of that name in
  the container's root-only env file. All send values over SSH stdin, never on
  a command line. Unknown or ungranted names fail closed. All tool output,
  histories and events are scrubbed of each value and its base64 and
  URL-encoded forms. This guards against accidental leaks, not hostile agents:
  an agent with a shell on the VM can read the value, and so can the owner at the
  terminal of an agent shell (agents never exec into containers). Rotation UI, external
  vaults, per-secret ACLs and audit dashboards are out of scope.
- MCP export lets the human owner use a hub agent's own built-in tools from
  external harnesses (Claude Code, Codex, Gemini CLI, opencode) through one
  Streamable HTTP endpoint, `{PUBLIC_ORIGIN}/mcp`. It exposes the same tools, with
  the same enablement, as the agent's hub runs, except `pause_work` and imported
  remote MCP tools, and no "chat with the agent" tool. Keys only bind an
  identity; no new permission system exists. The endpoint bypasses browser
  sessions and cookies and accepts only `Authorization: Bearer dsk_...`; unknown
  or revoked keys get 401 and revocation is immediate. A per-agent key (created
  in **Configure → Tools → MCP export** by a human who may operate that agent) acts as
  that agent, or at `/mcp/<agent_id>` as one of its descendants; a global key
  (**Platform settings → MCP**, root administrator) acts as Global Admin, or at
  `/mcp/<agent_id>` as any agent. Agent-shell containers use a sealed per-agent `shell` key
  (see Agent shells); sealed keys (`shell` and `vm:<vm_id>`) act only as their own agent,
  never descendants. Tokens are shown once; only a SHA-256 hash is
  stored. Agents cannot list or create keys. Each call uses the agent's own
  CloudStack identity and the durable mutation path (saved execution state,
  redaction, bounded output, uncertain outcomes), and is recorded as a run in a
  per-key, per-agent conversation "MCP · label" in that agent's conversation
  selector. That conversation is read-only history (never the default one opened for an agent): it never starts an LLM turn
  and is never resumed after restart. Escalation, skill and GPU requests made
  over MCP enter the normal owner queue and decision notes appear in that
  conversation; no model turn delivers them, so the harness reads the decision
  through `execution_state` (which includes `escalation_requests` and
  `escalation_limit` for both hub runs and MCP export). `{{mcp_key}}` (and the non-secret `{{mcp_url}}` and `{{mcp_hosts}}`, an `/etc/hosts` line `<address> <hostname>` the hub resolves at expansion time for guests whose DNS cannot resolve its name; empty for an IP-literal origin or an unresolvable name) work in
  the two named-secret sinks: `{{mcp_key}}` expands to a per-agent key labelled
  `vm:<vm_id>`, minted on first use, sealed so it can be re-expanded, scrubbed
  like secrets and revocable in the UI (the next use mints a new one). The agent
  never sees the token, and the key grants only that agent's own tools.
- These small inherited provider/MCP rules belong to the hub because CloudStack
  does not manage external model and tool access. They are not a second system
  for infrastructure permissions.
- Self-editing a system prompt cannot change enforced permissions or enabled
  tools. Configuring a child's prompt does not authorize assigning it a task.
- Changing an agent's configuration pauses its active actions and conversations,
  applies the new configuration, and resumes that work from the new state.
  Stop further dispatches during the transition and account for already-submitted
  remote actions. Do not start idle conversations or restart work explicitly
  stopped by the owner. Apply this behavior to agents affected by inherited
  access changes as well. Saving a model provider or MCP server without changing what
  running agents use (address, protocol, credential, headers, timeout, default model,
  enabled state) interrupts nothing, so **Discover models** and **Test tool calling**
  do not restart runs; a name change alone does not either.
- Each agent has an optional **Response limit** (tokens per answer, including reasoning;
  owner or parent agent, inherited by new subgroups). Empty means the model's own limit from the
  model list; if it reports none, the parameter is left out. When the context window is known,
  the request carries the response reserve instead: the limit capped at half the window for a
  chosen value and a quarter otherwise (8,192 when nothing is known). The Anthropic protocol
  requires the parameter, so 8,192 is sent there too when the model list reports no limit.
- Retain existing model-capability discovery and thinking-level configuration;
  no new model-management platform is required.

## Skills

- Skills have a required name, short description, and full text. Metadata appears
  in each eligible agent's context; full text is loaded only through `get_skill`.
- Shipped built-in skills (`dirigentenstab/skills/*.md`: `agent-shell-host`,
  `workspace`, `cloudstack-vm-lifecycle`, `cloudstack-triage-and-recovery`,
  `guest-and-escalations`) are synced automatically under Main Agent as
  globally shared, read-only (`builtin=1`) skills. They cannot be edited,
  re-shared, or deleted by agents or the owner; creating a new custom skill is
  the way to customize them.
- For custom skills (`builtin=0`), the creator and its ancestors can read and edit
  a skill, as can the human owner. Editors may share it with selected descendants
  of the creator without approval; recipients can read it but cannot edit or
  reshare it.
- Global sharing requires explicit human approval of the exact revision, either
  in the existing escalation queue or in the human skill editor. Editing removes
  global visibility until the new revision receives approval.
- `remove_skill` requests removal of a non-built-in skill the agent can read.
  Removal always requires human owner approval of the exact revision; requests
  never delete it immediately.
- The human owner can delete any custom skill directly with the editor's Delete
  button (after confirmation); this uses the same removal as an approved request
  and is audited.
- The sidebar has one tab each for Agents, VMs, Workspaces and Skills. They
  toggle: several views can be shown together, at least one stays on. A smaller
  **Revoked** toggle below adds revoked agents. The choice is remembered per user
  and browser.
- The Skills tab lists skills under their creating agent. Selecting a skill opens
  a minimal editor (read-only with a built-in note for built-in skills); names
  and descriptions are listed without loading full text. Existing skills (both
  built-in and custom) also include a collapsible **Usage** section (open/closed
  state remembered per browser, loaded lazily when opened) showing total
  `get_skill` call counts and a per-agent breakdown across visible agents from the
  newest 2,000 runs.
- Agents also have read-only `list_conversations` and `get_conversation_context`
  tools (hub runs and MCP export), strictly scoped to `(agent_id, human_id)`,
  returning cached fingerprint-keyed summaries (reusing saved compaction
  summaries when available so only any uncovered tail is summarized, otherwise
  summarizing with the agent's compaction or chat model and caching encrypted in
  `conversation_context_cache`).

## Quick switcher

- The sidebar remains the primary navigation. A header search button and Ctrl/Cmd+K
  (not while the terminal has focus) open a dialog with one input and a filtered list of
  the agents, the current agent's conversations, VMs/workspaces and skills already loaded
  in the page, plus a lightweight `Search messages for "<query>" (all agents)` action when
  the query is non-empty that opens cross-agent message search without decrypting histories
  on keystrokes. Arrow keys and Enter select through the same handlers as the sidebar and
  conversation selector; Esc closes it.

## Context compaction

Retain current configurable automatic compaction behavior, plus manual on-demand
compaction (**Compact now**) and stored summary inspection (**Compaction summary**)
in the Run details menu for idle, non-imported, non-MCP conversations, including:

- A selectable compaction provider/model.
- A configurable percentage threshold for automatic compaction.
- Existing context-window discovery, manual override, and usage display.
- Preservation of the full transcript and durable operation state while reducing
  the history sent to the model (a stored compaction summary remains active for
  that conversation even when automatic compaction is disabled).

Compaction supports long autonomous conversations; it is not a reason to impose
hard task-length limits. This requirement does not request a redesign of the
current compaction settings.

## VMs and guest access

- The hub's primary responsibility is VM infrastructure administration.
- The selected agent's view shows VMs within its native scope, including status,
  available SSH connection details, and links to the VMs in CloudStack.
- The agent's header settings menu has a read-only Activity dialog: CloudStack
  `listEvents` for the agent's own domain (not subdomains), read live with the
  viewer's own CloudStack session after the usual domain authorization, merged
  newest-first with hub audit rows where the agent is actor or target. Events are
  never copied into the hub. Secrets are redacted; the level filter
  (All/INFO/WARN/ERROR) applies to CloudStack rows. It shows the latest 50 rows
  with "Load more" extending both sources.
- This VM list is informational. Start, stop, restart, delete, and other VM
  actions remain available through chat and CloudStack, not duplicate GUI buttons.
- The owner normally uses SSH or the CloudStack console to work inside VMs and
  run dedicated development harnesses there. Those harnesses are independent
  workloads; the hub does not orchestrate their agents or import their hierarchy.
- Main and subgroup admins can still execute commands inside VMs they control.
  Guest administrator privileges are the default, not an additional opt-in for
  each managed VM. This can use an SSH account with elevated privileges; direct
  root login is not a product requirement.
- Parent admins can execute guest commands in descendants' VMs, authorized using
  their own CloudStack identity rather than borrowing a child agent's identity.
  Guest authentication must still be established; native VM control alone does
  not manufacture an SSH credential for an arbitrary existing machine.
- Configure the owner's SSH public key centrally once and add it to newly
  created VMs alongside agent access. Do not require per-VM manual SSH setup for
  compatible managed deployments. VM enrollment never needs the owner's private
  SSH key. The embedded SSH terminal uses the VM's managed access key after native
  authorization; the hub stores no owner private key.
- Managed VMs keep the agent-chosen `name` (unique within the account; native CloudStack
  validates it) and fall back to a generated `ds-vm-` name. The sidebar lists only VMs
  CloudStack still returns; stored access rows for destroyed VMs are kept, not deleted.
- The sidebar tabs separate `VMs` from `Workspaces`: a VM is a workspace when
  CloudStack tags it `dirigentenstab-workspace` (any value) or its hypervisor is `External`.
  Workspaces appear only under `Workspaces`, with a terminal icon, and open the same VM view.
  Each VM leaf carries a small state marker (▶ running, ■ stopped, ◆ other) from the `listVirtualMachines` state already in
  the hierarchy data (Running moss, Stopped grey, anything else terracotta; no extra call).
  The VM view's details dropdown shows CPU, memory and network sparklines (inline SVG
  polylines, last 6 hours) from CloudStack `listVirtualMachinesUsageHistory` for the signed-in
  human, fetched when the view opens and refreshed at most once per 60 s; the section is
  hidden when the API is missing, forbidden or returns fewer than two points. The hub keeps
  no time series, only a 60 s in-memory cache.
- Agent shells give every agent a per-agent terminal, switched with a **Chat | Terminal** toggle in
  the agent view (`?agent=<id>&view=terminal` restores it). The toggle appears only when an
  agent shell host resolves. The host is a managed VM whose `vm_access.owner_agent` is Global
  Admin or the root Main Agent (a lower agent must not be able to redirect other agents' keys
  into a VM it controls). It is designated by **Platform settings → Agent shell host**
  (root administrator), or, when that is Off, by CloudStack tagging exactly one such VM
  `dirigentenstab-agent-shell-host` (any value); several qualifying tagged VMs are an error until the
  setting picks one. Eligibility and ownership are re-checked on every open. When no host
  resolves, Platform settings offers **Set up with <Main Agent>**, and **Re-run setup with <Main Agent>** when one
  does: with the owner's click the hub syncs the built-in
  `agent-shell-host` skill on the root Main Agent and starts a new conversation asking it to prepare the host
  (Docker, image, isolated network, sshd drop-in, firewall, tag) or, when re-running, to check and repair it idempotently.
  The image is either built on the host from `docker/agent-shell/` or pulled from the published
  `ghcr.io/candlelightner/dirigentenstab-shell` (amd64; weekly `latest`, one tag per release) and tagged locally;
  the hub only ever uses the local name.
  Opening the terminal needs only the normal right to operate the agent: the hub connects with the
  host's managed key and runs fixed `sudo -n docker` commands (never a host shell for the human):
  it ensures container `ws-<agent id>` from image `dirigentenstab-shell:latest` on the
  `dirigentenstab-shells` network (no docker socket, host mounts, privileges or capabilities;
  home on volume `ws-home-<agent id>`), and execs one fixed command as user `dev` that attaches to the
  container's lasting terminal session (see Lasting agent terminals). The container's
  environment file (root-only, written over SSH stdin) carries a per-agent export key labelled `shell`
  (minted on first use, revocable like other keys; after revocation the next open mints a new key
  and recreates the container) and the MCP URL, which a login script registers with Claude Code,
  Codex and opencode by variable reference (re-registered when the URL changes). Missing image or network is reported, never created.
  MCP tunnel: shells never use `PUBLIC_ORIGIN` or any hub address, so the host and its containers work wherever
  the VM runs and however the hub is exposed (tailnet, loopback, proxy); the only dependency is that the hub can SSH
  to the host. While a host is designated the hub holds one long-lived SSH connection to it (background task,
  reconnect with backoff, restart when the designated host changes, stop when none; keepalives detect a dead
  link) and requests a remote TCP forward that sshd listens on at the `dirigentenstab-shells` network's gateway
  address (172.30.0.1 by default), port 3901. Each forwarded connection is handled in the hub process and piped to
  a second in-process HTTP server on a private unix socket. Its ASGI wrapper passes only `/mcp` (and `/mcp/...`) and
  `/healthz` to the app and answers 404 to everything else (login, UI, websockets), so a container can neither guess
  passwords nor trip the global login rate limit. Containers
  get `DIRIGENTENSTAB_MCP_URL=http://<gateway>:3901/mcp/<agent id>` (part of the `dirigentenstab.config` label, so existing
  containers are recreated) and speak plain HTTP over the VM-local bridge; SSH provides confidentiality between VM
  and hub, per-agent bearer keys still authorize every call, and nothing is exposed off the VM. sshd on the host needs
  `GatewayPorts clientspecified` (drop-in `/etc/ssh/sshd_config.d/60-dirigentenstab-shells.conf`) and the VM firewall
  must accept `172.30.0.0/24 -> <gateway>:3901` in INPUT before dropping container traffic to the host; the hub never edits
  sshd or firewall, the `agent-shell-host` skill does. If the forward cannot be established the terminal still opens
  and its status shows `MCP tunnel unavailable: <reason>; re-run the agent-shell-host setup`.
  Logins: (1) Env logins. Every secret granted to the agent is written into the container's env file as
  `NAME=value` (names that collide with `DIRIGENTENSTAB_*`, `PATH`, `HOME`, `LD_*`, `LC_*` and similar, and
  values with newlines, are skipped and reported in the terminal status). The container is recreated when the
  set of granted names or a secret's update time changes (label `dirigentenstab.config`, a SHA-256 over names,
  update times, the sharing flag and the home size; never values). Because a lasting session keeps its environment
  for days, a withdrawal does not wait for the next open: every 30 s the hub checks, over the tunnel's SSH connection,
  what each of its containers still holds (label `dirigentenstab.grants`, one hash per granted secret version, and
  `logins`), and removes a container that holds a secret that was since revoked, deleted or replaced, the shared
  logins after sharing was turned off, or either of them after the agent itself was revoked. Its session ends, open views say so, and the next open creates a fresh container
  (the home stays). New grants wait for the next open. An agent whose ancestry cannot be verified right now (CloudStack
  unreachable) is checked again at the next pass; a hub that is down checks when it is back. The owner stores the long-lived token of
  `claude setup-token` as `CLAUDE_CODE_OAUTH_TOKEN`; `GH_TOKEN`, `GEMINI_API_KEY` and `OPENAI_API_KEY` work the same way. (2) File logins.
  Docker volume `ws-logins` is mounted at `~/.logins` in every agent container (Platform settings -> Share
  harness logins across agents, default on; off = no mount). The login script symlinks only credential files
  (`~/.codex/auth.json`, `~/.gemini/oauth_creds.json`, `~/.gemini/google_accounts.json`,
  `~/.local/share/opencode/auth.json`, `~/.config/gh/hosts.yml`, `~/.claude/.credentials.json`) into it and heals on every login: a real file
  (atomic rename replaced the link, or login predates the link) moves into the store when newer, else is
  discarded, then is re-linked; configs and histories stay per agent. Two containers refreshing one OAuth
  token at the same moment can log it out; logging in again fixes it. Single human owner: every agent shares the owner's logins.
  Home: each agent's home is a fixed-size sparse ext4 image `/var/lib/dirigentenstab-shells/homes/<agent id>.img` loop-mounted by the hub
  (fstab entry, mount point `<agent id>.mnt`; Docker's local driver cannot loop-mount) and exposed, through its `.dshome` directory inside the filesystem, as the bind volume `ws-home-<agent id>` (an unmounted image fails closed: the container does not start; the hub remounts before every start) (Platform settings -> Agent shell home size, GiB, default 5, 1 to 50). A phase-1 plain volume is
  copied into an image and replaced only after the copy succeeded. A larger setting grows the image
  (`e2fsck`, `resize2fs`) when the container is next recreated; homes never shrink. Under userns-remap the image root is
  formatted owned by the remapped uid 1000. On touch or narrow screens a key
  bar (Esc, Tab, Ctrl and Alt that arm for one key on a tap and lock on a double tap until tapped again, arrows, `| ~ / -`) sits above every SSH terminal; modifiers
  are applied by the server to typed characters and key-bar keys (double tap = within 400 ms, measured server-side).
- Lasting agent terminals: each agent container runs at most one zellij session (pinned official static build,
  verified by SHA-256 in the image; VM SSH terminals are untouched and stay a plain SSH shell). Opening the Terminal view
  attaches to it or creates it; closing the tab, losing a connection or restarting the hub only detaches, so programs
  keep running. It ends when its shell exits (`exit`, even with background jobs, which keep running; the next open starts a new one), when the container is recreated
  (changed or rebuilt image, changed grants, login sharing or home size, a new shell key or tunnel URL; on the next open,
  with a notice, or at once for a withdrawal, see above), or when the container or shell host restarts. The hub never
  stops idle containers. Nothing is serialized or resurrected. zellij only holds the session: locked mode with every key
  binding removed, no frames, bars or tips, and the programs inside get the keys they would get without it (a lone
  `Alt+P`, `Alt+_` or `Alt+Esc` is delivered after about a second, because they also start escape sequences). Docker's
  detach keys are moved from Ctrl+P Ctrl+Q to Ctrl+\ Ctrl+@ Ctrl+^, so only a lone `Ctrl+\` waits for the next key.
  The image runs in the `C.UTF-8` locale, and containers run with an init that reaps ended sessions.
  There is one view at a time: opening the terminal in another tab or on another device takes over (earlier clients are
  detached, so a forgotten phone does not shrink the desktop); the old view says it was opened elsewhere, offers
  **Reconnect**, drops `view=terminal` from its URL and never takes the session back on its own. Neither does an
  automatic reconnect or a page reload (a sleeping phone waking up, a restarted hub): while another view is attached they
  show the same notice. The toggle, **Reconnect**, and following a `?view=terminal` link take over.
  The mouse wheel and touch swipes scroll zellij's 10000-line scrollback; releasing a drag selection copies it to the
  clipboard (zellij sends OSC 52, honoured only in agent terminals and only right after a key or pointer action; a
  program inside can use the same way to copy), and Shift+drag selects with the browser terminal instead. An image from
  before this feature opens a plain login shell with a one-line hint to rebuild the image (**Re-run setup with <Main
  Agent>** rebuilds it; each agent gets the new image on its next open).
- Both terminal kinds (agent and VM SSH): when the connection drops (not when the remote shell exits or the user
  disconnects) the view reconnects by itself after 1, 2, 4, 8, 16 and then 30 s (8 attempts), and **Reconnect** works at
  any time; for a VM each reconnect is a new shell. A text-size control sets the terminal font size, remembered in the
  browser.
- Images can be pasted (an image file in the clipboard, intercepted only then), dropped or picked with an
  **Upload image** button in the SSH terminal of an agent shell or a VM (not the CloudStack console or Files). The browser
  downscales and uploads over HTTP exactly as in chat and the hub applies the same validation. The hub writes the
  file as `/tmp/dirigentenstab-pastes/paste-<UTC time>-<random>.<ext>` (hub-generated name): in the agent's
  container with the fixed command `sudo -n docker exec -i -u dev ws-<id> sh -c 'umask 077; mkdir -p … && cat > …'`
  over the existing managed connection, or on the VM by SFTP over the session's connection, audited as
  `terminal-image-paste`. It then pastes the absolute path and a space through xterm.js `paste()` so bracketed paste
  is honored and harnesses such as Claude Code or Codex attach the image.
- Shell images are a structured per-agent spec (`agents.shell_image`), never Dockerfile text: the hub
  renders a Dockerfile from a fixed template (`FROM dirigentenstab-shell:latest`, apt repos, one
  `apt-get install`, npm globals, pipx tools, `/opt/extra` downloads) with every value strictly validated and
  shell-quoted; there is no free-form `RUN`. Fields: `harnesses` (catalog `gemini`, `qwen`, `aider`, with fixed install
  commands, added to the base's claude/codex/opencode), `apt` (Ubuntu archive names, at most 50): both need no
  approval; `apt_repos` (`name`, https `uri`, `suite`, `components`, https `key_url`, rendered with `signed-by`),
  `npm`, `pip` (pipx, so the package must ship a command) and `urls` (`name`, https `url`, and a required lowercase `sha256`, saved to `/opt/extra/<name>` and verified with `sha256sum -c` during the build, so what the owner approved is what is installed) need owner approval.
  The effective spec is the agent's own spec if set, else the nearest ancestor's, else empty (the base image). The
  agent tools `get_shell_image` and `set_shell_image` act on the agent itself or a descendant (Global Admin: any):
  `set_shell_image` takes the desired final list per field; approval-free fields and all removals apply at once, and
  new approval-needing entries create exactly one escalation request showing the rendered steps; approval merges them
  into the target's spec, dismissal changes nothing. The owner edits all fields directly in Configure agent -> Advanced -> Shell image
  (no approval; clearing everything inherits again). On terminal open the hub builds
  `dirigentenstab-shell-<agent id>:<hash of Dockerfile and base image id>` on the host (`docker build -` over SSH stdin,
  no context, 15 minute bound enforced both by the hub and by `timeout 900` on the host, bounded error text; progress "Building image…" shows in the terminal status), serialized
  per agent; an empty spec uses the base image. A container whose image id differs from the expected one (spec change or
  rebuilt base) is recreated with its home volume kept, and the agent's older derived tags are pruned. Non-admin agents
  never get exec into containers; the spec is their only lever.
- These enrollment defaults apply to compatible new managed VMs. Existing
  machines are not silently modified; agents handle other guest setup as part
  of their assigned work. V1 does not promise automatic enrollment of every OS.
- Preserve verified guest host keys and protected agent credentials. Guest
  administrator access is not permission to execute arbitrary commands on the
  physical host running the hub or CloudStack.
- V1 supplies connection details, CloudStack links, an embedded SSH terminal,
  a file browser (browse, download, upload up to 100 MiB per file, spooled on the data volume rather than
  tmpfs and rejected with a visible message when too large) over the
  managed SFTP connection after the same native authorization, and
  CloudStack's native noVNC console (embedded or in a new tab). Console
  endpoints are requested just in time through the signed-in owner's own
  CloudStack session; the hub does not implement its own VNC service.

## vGPU support: explicit host-level exception

Retain the current vGPU capability: detect available vGPU profiles and prepare
capacity so CloudStack can use it.

Whole-GPU passthrough is supported without the host GPU controller, because CloudStack
prepares and assigns whole cards itself. An SSH-managed VM whose offering certainly gives
whole cards (CloudStack 4.21 and later: positive `gpucount`, `gpucardid`, `vgpuprofileid`
and `vgpuprofilename` `passthrough`) is deployed, started, stopped and changed through
CloudStack's normal path with the hub's normal durable handling. An offering that cannot be
classified with certainty takes the controller path, which refuses what it does not know.
CloudStack's offering visibility and the GPU quotas of every ancestor apply, controller or
not. Where the controller is installed, its ancestor policies apply too: taking a whole GPU
needs the profile "Whole GPU (passthrough)" on the agent's own domain and every ancestor,
otherwise it is refused; stopping and destroying need no policy. The hub refuses a whole
card that carries vGPU slices CloudStack has not discovered (CloudStack keeps back the ones
it knows), and the controller never slices a card that a VM, running or stopped, holds as a whole.

The existing host GPU controller is the explicit exception to CloudStack-only
infrastructure enforcement. Retain its host safety checks, ownership rules,
ancestor GPU policies, and existing distinction between agent operations and
human platform-administrator policy/ownership changes. Agents must not bypass
those boundaries or use the controller as a fallback for native permission denial.

GPU policy and ownership are configured per agent, not in a separate dialog: the
human platform administrator's Configure dialog for an agent has a GPU section
(shown only when the GPU controller is configured) that edits the policy of that
agent's own domain, shows the parent's effective allowance by agent name, lists
GPUs owned by the agent, assigns free unclaimed GPUs to it (an owned GPU is usable
by the agent and its parents, not its subagents), releases a free owned GPU back to
unassigned (explicit release plus claim is the only way ownership moves) and prepares authorized GPU
offerings. A policy that exceeds an ancestor is saved only after a confirmation that
lists, per ancestor, exactly what widens (profiles, a maximum raised only as far as
needed, flags) and which other descendants' explicit policies become more effective;
ancestors are then saved top-down before the agent. Recovery of saved GPU operations
(reconcile, resume) lives in Platform settings and beside the operation in Resources.

With the GPU controller configured, the "Resources" section shows a GPU card to everyone who
can sign in; without it, the platform administrator sees the card if CloudStack knows whole
GPUs. It has one block per mdev-capable GPU of the host, ordered by PCI address: name,
address, memory in use and total, and each slice with profile, size and state (its VM and
agent, free with the agent that owns it, or reserved). Someone who may not see a VM or agent
gets "in use" or "name hidden" instead of its name; the hub removes the names before the page
gets them. A card held by a VM as a whole, or one that cannot be sliced, is one block with the
entry "Whole GPU" and its VM or "free". GPUs that the controller does not manage are marked so.
The controller manages the GPUs named at its installation. It places new slices on a GPU with
room, and only if none has room does it switch the unused slices of another; slices and VMs of
the other GPUs stay untouched. One unfinished operation still blocks new vGPU work on all of
them, because CloudStack picks a slice by profile, not by GPU, and the outcome of an operation
is proven against all running CloudStack jobs. Whole-GPU operations are not blocked by it.
Every unfinished operation (`preparing`, `dispatching`, `reconciliation`) appears with action,
VM, agent and age and the note that it blocks new GPU work and `dirigentenstab update`. The
platform administrator gets Reconcile (only checks) and, for a saved pre-dispatch plan, Resume
(runs it, after a confirmation) right there. The card loads apart from the rest of Resources,
only while the panel is open and at most once per 60 s per page, and says so when the
controller is slow, unreachable or older than the app. While Resources is closed, the platform
watchdog reports operations left open (see "Platform status").

The controller closes an unfinished operation by itself only when a read proves its outcome.
A VM start counts as proven when the VM is Running and its CloudStack job succeeded, or when
it is Running and CloudStack has allocated it exactly the slices its offering calls for; this
includes a start interrupted during its preparation. Everything else stays for the owner and
is never repeated automatically.

Agents can never change GPU policy or ownership themselves. When escalation requests
are enabled and the GPU controller is configured, `request_gpu_profiles` queues a
`grantGpuPolicy` request in the existing escalation queue for the requesting agent's
own domain only: host profiles validated against the controller, optional higher
maximum. The owner's decision view shows the widening plan approval would apply;
approval recomputes it with the owner's current session and applies it top-down,
dismissal changes nothing. `request_gpu_devices` likewise queues an `assignGpuDevices`
request for the requesting agent's own domain (canonical device UUIDs, e.g. from a GPU
ownership refusal); approval releases the listed free devices from their current owner
and assigns them to the requester with the owner's current session.

Retaining this feature does not automatically add a GPU-worker image factory,
guest licensing service, or development-workload orchestration to V1.

## Installation and implementation boundaries

- Retain the current `setup.sh` workflows: preflight, native installation,
  connection to an existing CloudStack installation, and verification. Preserve
  supported installation outcomes without treating every current implementation
  mechanism as a permanent requirement.
- Connecting to an existing CloudStack is the main path: a container, an
  administrator API key and the browser. It installs no packages or host services;
  host health and vGPU control are optional host helpers. The full installation on
  an empty Ubuntu 24.04 server remains supported.
- Setup checks `.env`, names, port, networks, Docker, resources and, for an existing
  CloudStack, its API and key before it changes anything. It reports every problem
  at once and exits nonzero. The port of the already running app is not a problem.
  It also refuses a checkout whose migrations are newer than its published image.
- The operator maintains an installation from its checkout on the host with
  `dirigentenstab update`, `backup`, `schedule`, `restore`, `doctor` and `uninstall`;
  without a command `dirigentenstab` runs the application. `update` installs a published release and
  returns to the previous image, and to the previous database if it was migrated,
  when the new release is not healthy. No command discards a database without
  keeping it aside, except `uninstall --data`, and an interrupted one can be continued.
- `dirigentenstab schedule` installs a systemd timer that writes one complete,
  checked archive per run into a folder and keeps a chosen number of them. When
  CloudStack's databases are on this host, the archive also has them and
  `/etc/cloudstack`; `restore` takes only the app's part. Root runs an installed,
  root-owned copy of the program, never the checkout. A run refuses a folder whose
  drive is not mounted, stops before filling the disk, and deletes only the
  schedule's own older archives, only after a new one is complete. Uploading is
  left to a tool of the operator's choice and VM disks to CloudStack's own backups
  (`docs/BACKUP.md`); the app has no function for either.
- `uninstall` lists and, after a typed confirmation, removes the container and the
  app's host helpers. Data, secrets, `.env` and backups go only with `--data` and a
  second typed confirmation. Helpers that VMs can depend on for networking go only
  with `--vm-network`. It refuses while a GPU operation is unfinished, can be
  repeated, and never touches CloudStack, its VMs, Docker or the checkout.
- Retain the current stack unless an agreed requirement cannot reasonably be met
  with it. Do not add frameworks, service layers, or general-purpose orchestration
  abstractions just to implement this specification.
- Preserve existing VM data, credentials, and conversation history when removing
  unwanted features (owner-initiated conversation deletion excepted). Removing delegation must not delete prior conversations or
  discard records of remote operations whose outcomes remain unresolved.
- Keep the hierarchy, direct chat, central configuration, VM overview, and task
  status usable in the existing desktop and mobile GUI. Clean up UI/UX where
  feasible while preserving the existing layout.
- Implement the agreed workflows with reasonable failure handling. Do not expand
  V1 into exhaustive edge-case machinery; agents are responsible for investigating
  and handling operational situations within their authority.

## Platform status

- A host-side watchdog writes a read-only, secret-free `status.json` (hosts,
  management API, system VMs, capacity, host `resources`, `issues`, owner-only `actions`, and an
  `updated` timestamp). Compose mounts `/var/lib/dirigentenstab/platform` read-only
  at `/platform`; `PLATFORM_STATUS_FILE` overrides the path. A missing file, invalid
  JSON, or a status older than 300 seconds is "unknown/stale" and never blocks work.
  Create the host directory before `docker compose up` (otherwise Docker creates it as root).
- Native setup installs the watchdog's service and timer (idempotent; `--existing`
  only on a host this installer set up natively, otherwise the operator runs its
  installer), and `dirigentenstab update` keeps an installed one current.
- The watchdog also reports available memory, swap use and the free space of the
  VM storage, database and Docker file systems. A value past its limit is listed
  first in `issues` and makes the status unhealthy. It only observes and warns: it
  never kills processes, stops VMs or frees memory. Default limits: available
  memory below a tenth of the host's (at least 2 GB, a quarter on hosts under
  8 GB; at most 8 GB), swap more than 75% used while available memory is below
  twice the memory limit (idle pages left in swap are normal), free disk space
  below a tenth of the file system (at most 20 GB). `HOST_MIN_AVAILABLE_MEMORY_MB`,
  `HOST_MAX_SWAP_USED_PCT` and `HOST_MIN_FREE_DISK_GB` in `.env` override them
  once the watchdog installer has run again. `HOST_MAX_SWAP_USED_PCT` changes only
  the swap percentage: the memory condition still applies.
- The hub refuses, before anything is sent, an agent, MCP export or owner-approved
  request that would take more host memory than the memory limit leaves: deploy
  (also from a backup or as a VNF appliance) unless `startvm=false`, start of a
  stopped VM, scale up of a running VM, and revert to a memory snapshot of a
  stopped VM. The VM's size (offering or custom memory) counts when it is known,
  as do operations admitted since the last measurement. The message names the
  available memory, the VM's need and the limit. Only memory refuses; swap and
  disk space warn. Stop, delete, reads, reboot and reinstall always pass. The
  refusal applies only when the VM is certain to land on the watchdog's host (every
  `Up` and `Enabled` host is that one, or the request or VM names it). A missing,
  invalid or older than 300 seconds status never refuses; the hub logs a warning.
- The watchdog also reads the GPU controller's journal, if there is one, strictly read-only
  and lists every unfinished GPU operation older than one hour in `issues` (unhealthy, so
  the owner banner shows it): its age, the kind of action and the way to Reconcile, but no
  VM or agent names, because every agent can read the status. A missing, locked or damaged
  journal changes nothing else in the status.
- If a backup schedule is installed and two runs in a row have brought no good backup
  (at least six hours), the watchdog lists it in `issues`, without folder or cause, and
  makes the status unhealthy, so the banner and `doctor` show it. Without a schedule
  there is only a hint in `doctor`.
- A `Running` secondary storage or console proxy VM whose agent is not `Up` for 3
  minutes is listed in `issues` (unhealthy) with what does not work and what to do.
  It is only reported; the virtual router has no such agent, and an unknown agent
  state raises nothing.
- The watchdog also flags `cloudstack-agent`/`cloudstack-management` whose JVM runs
  JDK files deleted by an upgrade (unhealthy; they cannot spawn processes, which
  CloudStack reports as insufficient capacity) and restarts them, only while no
  CloudStack job is running, at most once per 15 minutes per service. Reported
  capacity applies the cluster CPU/memory overcommit ratios.
- Agents have a read-only `platform_status` tool (status, summarized `issues`,
  `stale`; never `actions`). After a placement or start failure, and before
  retrying, they check it and wait or report instead of retrying when a host is not Up.
- Managed VM deployment and GPU deploy/start refuse immediately with a rejected
  error, before any deployment row or CloudStack call, when a fresh status shows a
  host that is not Up.
- The owner sees a compact warning banner with the `issues` while a fresh status is
  unhealthy, or a subtle "Platform status unavailable" note when stale, refreshed
  every few seconds.
- `/healthz` stays an unauthenticated liveness check. With `METRICS_TOKEN` set (off
  by default), `/readyz` (JSON: database writable, CloudStack API reachable, platform
  status fresh, per-provider last success/error from run history; 503 when the
  database or API fails) and `/metrics` (Prometheus text) answer to
  `Authorization: Bearer <token>` only; without a token they do not exist. Neither
  exposes secrets.
- A collapsible "Resources" section sits at the bottom of the sidebar, above Settings.
  Its open/closed state is remembered per browser; open, its content scrolls within about
  a third of the window height, so the hierarchy stays usable; collapsed it shows a one-line
  summary such as `CPU 31% · RAM 43% · Disk 15%`. For the owner (root administrator)
  it renders the same `status.json` feed with no extra CloudStack calls: CPU, memory
  and local-storage bars (a marker at the CPU/memory allocation threshold, attention
  color at or above it), host state with "since", system VM states, secondary NFS
  stuck, `issues`, the last three watchdog `actions` with relative time, and a
  stale note. For the selected agent's CloudStack domain, anyone who can see it also
  gets usage against limits (VMs, vCPU, RAM, primary storage) from the `listDomains`
  record `hierarchy()` already fetched; an `Unlimited` or -1 limit shows a plain
  count without a bar. The hub stores nothing for either part. While the panel is
  expanded, the owner also sees real usage per host (CPU %, memory used of total) from
  CloudStack `listHostsMetrics`, called through the owner's session at most once per
  60 s per page and never while collapsed; a failed or missing API hides the lines.
  The GPU card in this section is described under "vGPU support".

## Explicitly outside V1

- Agent-to-agent task assignment, delegation tools, and delegation execution.
- Orchestration of development agents or harnesses running inside VMs.
- Scheduled or recurring tasks.
- Artificial task spending, request, tool-call, or elapsed-time caps.
- Additional human-user product workflows or a separate authentication system.
- Duplicate CloudStack permission enforcement or a replacement CloudStack dashboard.
- Direct VM lifecycle buttons in the hub's informational VM list.
- External notification integrations other than Web Push for escalation requests.

Previous audit suggestions, such as conversation archiving or a broad refactor,
are not approved requirements merely because they appeared in the audit.

## Acceptance scenarios

1. The owner asks the main agent to create a restricted testing subgroup. It
   creates the native domain and admin agent without a separate approval; both
   appear in the hierarchy. Restrictions apply through CloudStack itself.
2. Disabling native subgroup-creation authority prevents creation through both
   GUI-driven actions and agent requests, without credential escalation.
3. A subgroup admin completes an owner-assigned VM task autonomously inside its
   scope. It cannot assign that work to another agent.
4. The owner closes the browser, signs out, or lets the session expire; accepted
   tasks continue under their agents' own credentials and current permissions.
   After an application restart, unfinished work checks any uncertain operation
   outcomes and continues without routine manual repair. Revoked agent authority
   still prevents subsequent unauthorized actions.
5. Two conversations on the same agent work independently. A message or Stop in
   one affects only that conversation. The agent receives its active-conversation
   count, and a stopped conversation does not restart merely because the app does.
6. A new subgroup inherits configuration and permitted external tools. Disabling
   a tool at its parent prevents subsequent child calls while retaining the child
   selection. Re-enabling it restores access subject to other ancestor restrictions.
7. A new install seeds the default prompt, and clearing it leaves only the
   hardcoded tool semantics. An agent can change its own prompt but cannot change its own model or enabled
   tools. Its parent can change those settings only within its own allowance.
   Configuration changes pause the affected agent's active work and resume it
   under the new state without restarting explicitly stopped conversations.
8. A compatible new VM receives the owner's SSH public key and agent guest-admin
   access. The owner sees status and connection details; a parent can administer
   the guest after authorization under the parent's own CloudStack identity.
9. A long task continues through configurable context compaction without losing
   the full transcript or pausing solely because an artificial task budget expired.
10. Authorized vGPU preparation makes detected profile capacity available to
    CloudStack while preserving existing host-controller safeguards. A whole-GPU
    offering is deployed, started and stopped without the controller.

These are behavioral checks for later implementation. They do not prescribe a
new testing framework, scheduler, or distributed execution architecture.
