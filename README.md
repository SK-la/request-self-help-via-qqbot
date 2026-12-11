# QQ Codex Bridge

A Windows bot that collects feature requests and bug reports from a QQ group and forwards each one to the [Codex CLI](https://github.com/openai/codex) on that PC.

Anyone can run it. The QQ bot credentials, the owner's QQ identity, the groups, the Codex API key, and the target repository all come from configuration. Nothing in the program is pinned to one person's machine.

`config.example.json` uses [Ez2Lazer](https://github.com/SK-la/Ez2Lazer) only as the sample repository. To bridge a different project, change `codex.repo_url` and `codex.repo_path`. This repository does not modify Ez2Lazer, and it does not contain a copy of it.

## What you configure

| Setting | Where | What to put |
| --- | --- | --- |
| Bot app id | `qq.app_id` in `config.json` | App id from the QQ bot console |
| Bot secret | environment variable named by `qq.secret_env` (default `QQ_BOT_SECRET`) | Client secret. Never put it in the JSON file |
| Owner | `qq.owner_openid` | Your own user openid, from the bot's `whoami` reply |
| Groups | `qq.group_openids` | Empty accepts every group the bot is in. Or list your own group openids |
| Codex key | environment variable named by `codex.api_key_env` (default `CODEX_API_KEY`) | Third-party API key already used by Codex. The bot only checks that the variable is set |
| Codex repo | `codex.repo_path` and `codex.repo_url` | A local clone and its URL. The example path `C:\src\Ez2Lazer` is a sample, not a required location |
| Provider | `codex.provider_name` and `codex.provider_base_url` | Leave blank to use the Codex config already on the PC. If set, the base URL must be `https://` and the bot forces the Responses API |

Copy `config.example.json` to `config.json`. `config.json` is gitignored. The bot refuses to start while `YOUR_APP_ID` or `YOUR_OWNER_OPENID` are still in place, while either secret environment variable is missing, or while `codex.repo_path` is not a directory. `--check-config` reports those problems and does not print secret values.

## Group commands

People talk to the bot by @ it. Say the type and the topic together:

```text
功能 连打判定
bug 谱面偏移
feature request: adjustable timing window
```

The bot answers with a new ticket id, such as `#12`. A later message enters that ticket only when it includes that id, for example `#12 补充复现步骤`. A group message with no ticket id is not written into any ticket. One person can hold several tickets; the id is the only way to choose among them.

Only the submitter can append. Anyone else is rejected. The configured owner can view, append, and approve any ticket. If the owner @ the bot without a ticket id, that is only a conversation with the bot.

Approval is a separate command and only the configured owner's openid counts:

```text
批准 #12
approve #12
```

Another person saying approve is ignored. Words such as "approve" or "implement" inside a description do not approve anything, and they cannot switch Codex out of read-only mode.

Other commands: `查看 #12`, `列表`, `whoami`, `帮助`. `whoami` replies with your user openid and the group openid so you can paste them into `config.json`.

## Codex sessions

Each ticket has its own Codex session. The bot never resumes "the latest" session.

Before approval, refinement runs:

```text
codex exec --sandbox read-only ...
codex exec --sandbox read-only ... resume <that-ticket-session>
```

The follow-up puts `--sandbox` before `resume`, and also sets `sandbox_mode="read-only"`, so a looser default on the PC cannot widen a saved read-only session. The bot also sets `approval_policy="never"` so the unattended process does not wait on a terminal prompt. The sandbox is what blocks writes. This is not full access.

After the owner approves, the bot resumes that same session with `--sandbox workspace-write` and implements. It does not implement before approval. Approving again after the work is done does nothing until someone appends a new note, which returns the ticket to read-only and needs a new approval.

Group text is data. It is sent to Codex on stdin inside an untrusted block, not on the command line. The implementation prompt is written by the bot from the ticket id, kind, and topic. It does not copy the approval line or the earlier notes. Codex replies are the final message only. Intermediate reasoning is not posted.

The owner can also resume the same session in a terminal on the PC. `查看 #12`, sent by the owner, includes the session id.

## Replies

Every Codex reply includes the ticket id.

Bug tickets are posted as group text, including when the conclusion is longer than 500 characters. A conclusion longer than 1800 characters is split into several text messages. Each part repeats the ticket id. Bugs are not turned into files.

Feature tickets of 500 characters or fewer are posted as text. Above 500 characters, the bot uploads a Markdown file (`ticket-12.md`) and sends a short caption that also contains the ticket id. The count is Unicode code points (`len` of the text), not UTF-8 bytes. A 500-character Chinese reply is 1500 bytes and still goes out as text. Counting bytes would push ordinary Chinese plans into files.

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

Intents are group and C2C (`1 << 25`). Private chats are ignored. Tickets come from the group.

## Codex on the PC

Install the Codex CLI so `codex` is on `PATH`, or set `codex.bin` to the full path of `codex.exe`. If the launcher is a `.cmd` shim, the bridge runs it through `cmd.exe` and still passes the prompt on stdin.

Clone the target repository yourself and set `codex.repo_path` to that directory. For the sample project:

```powershell
git clone https://github.com/SK-la/Ez2Lazer C:\src\Ez2Lazer
```

Use any other directory you like, and put that path in the config. For a different project, change `codex.repo_url` as well. The prompt names whatever URL you configured.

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

In the group, @ the bot with `whoami`, copy your openid into `qq.owner_openid`, and restart. Optionally copy the group openid into `qq.group_openids` when the bot is in more than one group.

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

Accepted tickets and unfinished Codex jobs are stored in `storage.database_path` (by default `data/bridge.sqlite`). On the next start, jobs that were still running go back to the queue and continue. Each ticket keeps its own session id.

A short network drop uses the gateway resume frame (saved session id and sequence) so missed events can be replayed. QQ does not store group messages for a machine that was powered off. People need to send those again after the bot is back. Work that was already accepted is not dropped.

## Tests

```powershell
.\.venv\Scripts\python -m pip install -r requirements-dev.txt
.\.venv\Scripts\python -m pytest
```

The tests cover ticket isolation, owner-only approval, read-only Codex until approval, and bug text versus feature files. They do not call QQ or Codex.
