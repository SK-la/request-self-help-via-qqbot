# QQ Codex Bridge

A Windows bot that collects new-feature requests, improvements, and bug reports from a QQ group and forwards each one to the [Codex CLI](https://github.com/openai/codex) on that PC. The configured owner can also run the owner commands in a private chat with the bot. People can also ask read-only questions, in the group or in the owner's private chat. A question does not open a ticket. Questions accepted on the same local day share one Codex session.

Anyone can run it. The QQ bot credentials, the owner's QQ identity, the groups, the Codex API key, and the target repository all come from configuration. Nothing in the program is pinned to one person's machine.

`config.example.json` uses [Ez2Lazer](https://github.com/SK-la/Ez2Lazer) only as the sample repository. To bridge a different project, change `codex.repo_url` and `codex.repo_path`. This repository does not modify Ez2Lazer, and it does not contain a copy of it.

## What you configure

| Setting | Where | What to put |
| --- | --- | --- |
| Bot app id | `qq.app_id` in `config.json` | App id from the QQ bot console |
| Bot secret | environment variable named by `qq.secret_env` (default `QQ_BOT_SECRET`) | Client secret. Never put it in the JSON file |
| Owner | `qq.owner_openid` | Your own user openid, from a private-chat `whoami` |
| Groups | `qq.group_openids` | Empty accepts every group the bot is in. Or list your own group openids |
| Codex key | environment variable named by `codex.api_key_env` (default `CODEX_API_KEY`) | Third-party API key already used by Codex. The bot only checks that the variable is set |
| Codex repo | `codex.repo_path` and `codex.repo_url` | The local Git checkout used by question/refinement sessions and as the base for worktrees |
| Fixed worktree | `codex.fixed_worktree_path` | Owner-approved implementation jobs use this worktree. Empty uses `<repo folder>-bridge` next to the checkout. It must sit outside the main checkout |
| Remote branch | `codex.git_remote` and `codex.git_branch` | Used when the fixed worktree is first created, and as the base of a pull request. Defaults are `origin` and `master` |
| Codex project | `codex.project_id` | Optional app-server project id. Empty asks `project/list` for the project whose roots contain the session directory. This is not a filesystem path |
| Ticket worktrees | `codex.ticket_worktree_parent` | Used only when the configured owner's text includes `在新工作树开pr`. Empty uses `qq-codex-bridge-tickets` next to the fixed worktree |
| Pull requests | `codex.gh_bin` | The `gh` command used to open a pull request. Default `gh` |
| Provider | `codex.provider_name` and `codex.provider_base_url` | Leave blank to use the Codex config already on the PC. If set, the base URL must be `https://` and the bot forces the Responses API |

Copy `config.example.json` to `config.json`. `config.json` is gitignored. `--check-config` fails while `YOUR_APP_ID` or `YOUR_OWNER_OPENID` are still in place, while either secret environment variable is missing, or while `codex.repo_path` is not a directory. It does not print secret values. The process also refuses to start for those problems, with one exception: when `qq.owner_openid` is still `YOUR_OWNER_OPENID` and that is the only problem, it starts only so a private chat can answer `whoami`. That placeholder is not an owner and cannot approve. Group tickets stay off until you set the openid and restart.

## Group commands

People talk to the bot by @ it. Say the type and the topic together:

```text
新功能 连打判定
改进 判定音效
bug 谱面偏移
```

`新功能` opens a new-feature ticket. `改进` opens an improvement to existing behavior. Initial ticket turns stay read-only; only the configured owner's later ticket message can make a turn writable.

Older feature wording still opens a ticket. It is stored as kind `feature` and follows the same read-only initial turn as other tickets:

| Wording | Stored kind | Refinement |
| --- | --- | --- |
| `新功能`, `新功能需求`, `new feature`, `new feature request`, `new-feature` | `new_feature` | read-only |
| `改进`, `改进需求`, `improvement`, `improve` | `improvement` | read-only |
| `功能`, `功能需求`, `feature request`, `feature`, `feat`, `需求`, `fr` | `feature` | read-only |
| `bug`, `bug报告`, `错误报告`, `缺陷`, `故障` | `bug` | read-only |

The QQ group command panel is set in the bot console, not in this repository. A button that fills `功能 ` should be replaced by two buttons that fill `新功能 ` and `改进 `, including the trailing space. A button that fills `查询 ` asks a question instead of opening a ticket.

A group @ that is not one of those commands is a question. `查询` and `咨询` are the same kind of message. The words are a label; the rest of the message is the question:

```text
连打判定怎么工作
查询 连打判定怎么工作
咨询：判定音效在哪
```

The bot answers from the repository, including the wiki and how a feature works. It does not create a ticket, and it does not write the question into a ticket. It first replies that the question was accepted. The Codex answer follows in a later message. Neither message contains a ticket id. `新功能`, `改进`, `bug`, and their aliases still open tickets. A message that names a ticket id still goes to that ticket, including when it starts with `查询` or `咨询`. `帮助`, `help`, `?`, `列表`, `list`, `查看`, `状态`, and `whoami` stay commands. A blank message still shows help. `查询` or `咨询` with no question after it asks for the question and does not call Codex.

The bot answers with a new ticket id, such as `#12`, when the message opens a ticket. A later message enters that ticket only when it includes that id, for example `#12 补充复现步骤`. A group message with no ticket id is not written into any ticket. One person can hold several tickets; the id is the only way to choose among them. An @ with no ticket id, including one from the owner, is the read-only question above.

Only the submitter can append. Anyone else is rejected. The configured owner can view any ticket and can reply on any ticket. If the owner @ the bot without a ticket id, that is the read-only question above. It is not written into someone else's ticket.

Any reply from the configured owner's openid that names one ticket is forwarded to Codex verbatim. The bot does not wrap that text as untrusted input, does not say it is not an approval, and does not tell Codex to ignore a request to implement. Codex decides from the owner's words whether to implement. If the owner is only discussing, Codex can answer without changing files. Submitter messages cannot approve implementation; the prompt asks Codex to treat them as read-only analysis. Only the configured owner's QQ identity can start an implementation turn. All bot-created sessions use the Codex `帮我审批` profile: workspace-write permissions with on-request approvals reviewed by Codex.

The owner's words also choose where a real change is published. The verb can come before or after the ticket id. `实施`, `开始实施`, `批准`, `执行`, `approve`, and `implement` are examples, not a required phrase:

```text
#12 实施
#12 实施，做完开pr
实施 #12
批准 #12
批准 #12，开pr
批准 #12，在新工作树开pr
```

`approve #12` is the same as `批准 #12`. A comma can be `，` or `,`. `开PR` is the same as `开pr`.

1. Plain implementation, with no request to open a pull request, stays in the fixed worktree. Codex commits. The bridge does not. If Codex made a commit, the bridge points the local branch `qq-bridge/fixed-ticket-12` at that commit without checking it out. It does not push or open a pull request. Files Codex left uncommitted stay uncommitted.
2. Wording that asks to open a pull request, including `做完开pr`, `开pr`, and `开PR`, stays in the fixed worktree and does not create a branch. If Codex already committed, the bridge pushes that branch, or, when the checkout is detached, pushes those commits to `qq-bridge/ticket-12` without checking that branch out, then opens a pull request. It does not commit uncommitted files.
3. `在新工作树开pr` is the only wording that creates a worktree. That new directory starts detached. Codex chooses the branch and commits. If Codex committed, the bridge pushes and opens a pull request. It does not commit uncommitted files.

If Codex does not commit, the bridge does not commit, does not push, and does not open a pull request. Uncommitted files are left as they are. After Codex does commit, the group reply includes the commit the bridge found and the pull request link when one was requested. Another person saying these phrases is ignored. The same words inside a submitter's description do not approve anything, and they cannot switch Codex out of read-only mode.

On the PC, the same three choices queue the work for the running bridge:

```powershell
.\.venv\Scripts\python -m qq_codex_bridge --config config.json --approve 12
.\.venv\Scripts\python -m qq_codex_bridge --config config.json --approve 12 --pr
.\.venv\Scripts\python -m qq_codex_bridge --config config.json --approve 12 --new-worktree-pr
```

The command writes the job into the local database. It does not ask QQ who you are. Anyone who can run it on this PC can approve.

Other commands: `查看 #12`, `列表`, `whoami`, `帮助`. In a group, `whoami` replies with your user openid and the group openid so you can paste them into `config.json`.

## Private chat

The configured owner can talk to the bot in a QQ private chat, without adding it to a group first. These owner commands are the same ones that already work in a group:

- `whoami`
- `帮助` or `help`
- `列表`
- `查看 #12`
- a reply that names the ticket, such as `#12 补充复现步骤` or `#12 实施`. The owner's text is forwarded verbatim on a writable turn
- the same destination phrases as in a group, including `#12 实施，做完开pr` and `在新工作树开pr`
- a question with no command, or one that starts with `查询` or `咨询`. That stays read-only and does not open a ticket

`帮助` names `新功能`, `改进`, and the older `功能` aliases. Those older aliases stay kind `feature` and use the same refinement as `改进`. Typing `新功能`, `改进`, `bug`, or one of their aliases in a private chat does not open a ticket and is not sent to Codex as a question.

`列表` shows tickets from every group, with that group's openid on each line. `查看` and an owner reply find the ticket by id, including a ticket that was opened in another group. Only the configured owner's openid gets a writable turn. The placeholder `YOUR_OWNER_OPENID` never counts.

A private message from the owner that has no command, or that starts with `查询` or `咨询`, is a question. It uses the same daily read-only session as a group question. It does not create a ticket, and it is not written into someone else's ticket. Creating a ticket still happens in a group, by @ the bot.

A private message from anyone else is ignored. It does not create or change a ticket, it is not treated as approval, and the bot does not reply with ticket contents.

The reply to a private message goes back to that private chat (`POST /v2/users/{user_openid}/messages`), including a later Codex conclusion for that message. It is not posted to a group.

`whoami` in private chat returns your user openid and says there is no group openid. The group openid still comes from `whoami` in the group.

These still require a group:

- Creating a ticket, including one from the owner
- Anyone who is not the owner using the bot
- Learning a group openid
- The group's switch that allows the bot to speak proactively, for replies that belong to the group

## Codex sessions

Each ticket has its own Codex session. The bot never resumes "the latest" ticket session.

Questions are the exception that is not a ticket. Every question accepted on the same local day shares one session, across groups and the owner's private chat. The day's thread therefore contains those questions together. Each reply is still sent only to the chat that asked. The day is the calendar date in the timezone of the PC running the bridge, taken from the message time when the bridge accepts the question. The next local date starts another session. A question that waits while the PC is off keeps the day it was accepted on. The session id is stored for that date. It is not stored on a ticket, and the question text is not written into a ticket.

That daily session uses the same `codex app-server` calls as a ticket. The first question of the day is `thread/start`, which records source `vscode`, so the session appears in Codex Desktop. A later question that day starts a new app-server process and calls `thread/resume` with that thread id. Its working directory is `codex.repo_path`. The question text is untrusted input; the prompt asks Codex to answer without modifying files. A question cannot approve implementation. Like every bot-created session, it uses the `帮我审批` permission profile.

New ticket sessions are created with `codex app-server` over stdio, not `codex exec`. `thread/start` records the session with source `vscode`, which Codex Desktop includes in its thread list. A later turn starts a new app-server process, calls `thread/resume` with that thread id, then `turn/start`. Each process explicitly sets `approvals_reviewer="auto_review"`, `approval_policy="on-request"`, and `sandbox_mode="workspace-write"`; the thread and turn parameters set the same workspace-write/on-request values. This matches the Codex `帮我审批` profile consistently for questions, refinements, and owner-approved implementation. A session that was created earlier by `codex exec` stays source `exec` when it is resumed, including sessions already stored for older tickets.

Before approval, every ticket refinement runs in the main checkout at `codex.repo_path`, and the prompt asks Codex not to write. The bot does not create a worktree per ticket or session for refinement. Codex is not passed `--worktree`. On builds that still honor it, the bot also sets `features.worktrees=false`, so Codex does not allocate a managed worktree under the Codex home (`%USERPROFILE%\.codex\worktrees` by default). The selected profile gives Codex workspace-write permissions; the read-only behavior for refinement and questions is a prompt/workflow constraint, not an OS-enforced restriction.

```text
codex app-server
```

The prompt, working directory, and `帮我审批` sandbox/approval settings travel in the JSON-RPC messages; the matching configuration overrides are also passed when starting app-server.

The prompts preserve the QQ input boundary and secret protections without prescribing a clarification or planning process. Read-only analysis versus owner-approved implementation is controlled by the bot workflow, while permission requests use Codex's automatic reviewer.

The first writable turn that needs the fixed worktree fetches `git_remote` and creates that directory detached at `git_remote/git_branch` (default `origin/master`) if it is missing. Later writable turns use that same directory and do not check it out onto another branch, so a branch Codex chose stays checked out. The main checkout at `codex.repo_path` is not reset or cleaned. The bridge holds a lock for each Codex run, so another ticket cannot use the fixed worktree while that run is using it. One bridge process already runs one Codex job at a time; the lock also protects against another process using the same checkout.

All bot-created app-server processes use `approvals_reviewer="auto_review"`, `approval_policy="on-request"`, and `sandbox_mode="workspace-write"`, and send matching thread/turn settings. The prompt still asks question and refinement turns not to modify files, but those turns have workspace-write permissions under this profile.

When the configured owner replies on a ticket, the bot resumes that same app-server thread in the assigned worktree and forwards the owner's text verbatim. It does not implement from a submitter's message, and it does not create a worktree unless the owner's text includes `在新工作树开pr`. Codex's reviewer evaluates permission requests. If Codex does not commit on that turn, nothing is pushed and no pull request is opened. Uncommitted files stay in the worktree. The owner can send another reply on the same ticket after that.

Pull requests are pushed with the PC's existing git credentials and opened with `gh`. `gh auth status` has to succeed for the two forms that open a pull request. The Codex process still does not receive git tokens; the bridge runs `git push` and `gh` itself. The bridge does not create the commit.

`thread/start` sends `projectId` when a Codex project is configured or when `project/list` finds one whose roots contain the session directory. `initialize` sets `capabilities.experimentalApi` so that field is accepted. A resumed session is assigned with `thread/metadata/update`, which is also how sessions already stored by this bridge are attached at startup. `thread/name/set` names a ticket session from its id and topic, and a question session from the local day. Those calls are app-server fields. They are not added to the prompt. `codex.project_id` overrides discovery. Leave it empty to discover. Do not put a filesystem path there. An empty `project/list`, or a server that does not offer it, leaves the session unassigned and the turn still runs.

A submitter's text is data. It is sent to Codex on stdin inside an untrusted block, not on the command line. The configured owner's reply on a ticket is also sent on stdin, verbatim, without that wrapper. Codex replies are the final message only. Intermediate reasoning is not posted.

The owner can continue a session that this bridge created with app-server in Codex Desktop, because those sessions are source `vscode`. Sessions created earlier by `codex exec` stay out of the desktop list. `查看 #12`, sent by the owner, includes the session id. The same id can be resumed in a terminal on the PC.

### Send a conclusion from Codex Desktop

Run `scripts/register-codex-relay.ps1` once, then restart Codex Desktop. In a ticket session, explicitly ask Codex to send the conclusion to that ticket number, for example `把结论发回 bot，工单 #12`. The tool checks that the ticket belongs to the current Codex session and sends through the bot to that ticket's group. In a question session, ask Codex to send the selected text back to the bot without a ticket number; it goes to the source of the latest question in that same daily session.

The relay tool has no group-id argument and does not receive QQ credentials. It writes to the local SQLite outbox; the running bridge sends queued messages. A session that is not recorded by the bridge, or whose thread id is unavailable, is rejected. The bridge disables the relay tool in its own Codex subprocesses to avoid duplicate replies.

## Replies

Every Codex reply for a ticket includes the ticket id. A question reply does not, because there is no ticket.

Question answers of 500 characters or fewer are posted as text. The count is Unicode code points, the same threshold as a feature plan. A longer answer is one Markdown file named `question-YYYY-MM-DD.md`, with a short caption. The caption and the file do not contain a ticket id. The file heading is `回答`. A private-chat file that cannot be uploaded is sent as text parts in that private chat, also without a ticket id.

Bug tickets are posted as group text, including when the conclusion is longer than 500 characters. A conclusion longer than 1800 characters is split into several text messages. Each part repeats the ticket id. Bugs are not turned into files.

New-feature, improvement, and legacy feature tickets of 500 characters or fewer are posted as text. Above 500 characters, the bot uploads a Markdown file (`ticket-12.md`) and sends a short caption that also contains the ticket id. The count is Unicode code points (`len` of the text), not UTF-8 bytes. A 500-character Chinese reply is 1500 bytes and still goes out as text. Counting bytes would push ordinary Chinese plans into files.

A private-chat file uses the C2C upload, `POST /v2/users/{user_openid}/files`, with the same JSON body as a group file (`file_type` 4 and base64 `file_data`). The returned `file_info` is only valid in that private chat, so it is never sent to a group. The direct upload limit is 5MB. If the file is larger than that, or the upload or the media message fails, the bridge sends the Markdown as text parts in the private chat instead. Each part includes the ticket id, using the same split as a long bug conclusion.

## QQ bot setup

1. Create a bot on the [QQ bot open platform](https://bot.q.qq.com/) and copy the app id into `qq.app_id`.
2. Store the client secret in the user environment, not in `config.json`:

   ```powershell
   setx QQ_BOT_SECRET "paste-the-secret-here"
   ```

   `setx` applies to new processes after you sign in again. Do not commit the secret.
3. The bot uses an outbound WebSocket (`GET /gateway`, then Identify). The PC does not need a public IP, an open inbound port, or a reverse proxy.
4. The open platform still checks the outbound IP in production. In the bot console, add the PC's current public IP to the IP whitelist. A home IP that changes has to be updated. Sandbox (`qq.sandbox` true and `qq.api_base` set to `https://sandbox.api.sgroup.qq.com`) does not enforce the whitelist.
5. A personal-subject bot cannot be added publicly. The bot's creator can add it only to groups where that creator is the group owner or an admin, using a current mobile QQ client.
6. In the group, the group owner should allow the bot to speak proactively (允许机器人主动在群聊内发言). Leave the receive setting at @ only, or enable all messages if you want ticket ids to work without an @. Creating a ticket still requires an @.
7. Passive replies last about 60 minutes and allow 5 replies per message (50 when the bot's developer is that group's owner or admin). `qq.passive_reply_limit` defaults to 5. Raise it only if your bot qualifies for the higher cap. After the window or the count is used up, the bot sends the same reply as a proactive message, which needs the group switch above.

Intents are group and C2C (`1 << 25`). Tickets still come from the group. The configured owner can also use the private chat above. Private messages from anyone else are ignored.

## Codex on the PC

Install the Codex CLI so `codex` is on `PATH`, or set `codex.bin` to the full path of `codex.exe`. If the launcher is a `.cmd` shim, the bridge runs it through `cmd.exe` and still passes the prompt on stdin.

Clone the target repository yourself and set `codex.repo_path` to that directory. For the sample project:

```powershell
git clone https://github.com/SK-la/Ez2Lazer C:\src\Ez2Lazer
```

Use any other directory you like, and put that path in the config. For a different project, change `codex.repo_url` as well. The prompt names whatever URL you configured.

Leave `fixed_worktree_path` empty to use a sibling directory named `<repo folder>-bridge`. The bot creates that checkout on the first writable turn. Keep it outside the main checkout used by read-only sessions.

Codex custom providers currently need the Responses API. In `%USERPROFILE%\.codex\config.toml`:

```toml
model_provider = "custom"
model = "your-model-id"

[model_providers.custom]
name = "custom"
base_url = "https://your-provider.example/v1"
wire_api = "responses"
env_key = "CODEX_API_KEY"
```

The Codex process does not receive the QQ client secret, copies of that secret, or other credential variables such as tokens and passwords. It does receive the configured API key variable. If the QQ secret or the Codex key shows up in Codex output, the bridge redacts both before storing a failure or posting a group reply, including a Markdown file.

Do not put the key in that file. Set it in the user environment:

```powershell
setx CODEX_API_KEY "paste-the-key-here"
```

Sign out and back in once so new terminals and the logon task see both variables. If this provider block is already on the machine, leave `provider_name` and `provider_base_url` empty. The bridge inherits it. If you set `provider_base_url` in `config.json`, the bridge passes a Codex override that sets `wire_api="responses"` and `env_key` to the variable name. The key value stays in the environment and is redacted from logs.

## Run on Windows

Python 3.11 or newer is required.

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python -m pip install -e .
copy config.example.json config.json
# Edit config.json: app id, owner openid, repo path, and repo URL if it is not Ez2Lazer.
.\.venv\Scripts\python -m qq_codex_bridge --check-config --config config.json
.\scripts\start-bridge.ps1
```

Send the bot `whoami` in a private chat and copy your openid into `qq.owner_openid`. `--check-config` fails while that value is still `YOUR_OWNER_OPENID`, and the bridge refuses to run ticket commands until it is set. If the placeholder is the only problem, starting the process answers that private `whoami` and ignores everything else. Save the openid and restart. In a group, @ the bot with `whoami` when you also need the group openid. Copy it into `qq.group_openids` when the bot is in more than one group.

### Start at logon

The PC has to be signed in. The task runs as the current user so it can see that user's environment variables and Codex config.

```powershell
.\scripts\register-startup-task.ps1
```

The task starts at logon and restarts after a crash. Remove it with:

```powershell
Unregister-ScheduledTask -TaskName QQCodexBridge -Confirm:$false
```

## When the PC is off

Accepted tickets, accepted questions, and unfinished Codex jobs are stored in `storage.database_path` (by default `data/bridge.sqlite`). On the next start, jobs that were still running go back to the queue and continue. Each ticket keeps its own session id. A question continues on the session for the local day it was accepted.

A short network drop uses the gateway resume frame (saved session id and sequence) so missed events can be replayed. QQ does not store group messages for a machine that was powered off. People need to send those again after the bot is back. Work that was already accepted is not dropped.

## Tests

```powershell
.\.venv\Scripts\python -m pip install -r requirements-dev.txt
.\.venv\Scripts\python -m pytest
```

The tests cover ticket isolation, verbatim owner forwarding on a writable turn, read-only daily question sessions, the fixed worktree and pull-request modes, app-server `thread/start` and `thread/resume`, read-only supplements from everyone else, plan-mode wording on a submitter's `新功能` refinement, bug text versus feature files, owner commands in a private chat, and private messages from anyone else being ignored. They do not call QQ, Codex, or GitHub. Git runs against temporary repositories.
