# contrib-tracker

Tracks your open-source contribution pipeline from GitHub: forks, claimed issues, assignments, PRs,
reviews and merges. It sends you a structured WhatsApp message whenever something happens, repeats
follow-up reminders when things stall, and keeps a Google Sheet with every repo, its status and the
history of what happened.

It is **read-only on GitHub**. It never comments, claims or pings anyone for you. When a nudge is due
it drafts the text (`nudge KEY`) for you to post yourself.

Pure standard library, Python 3.11+. GitHub access goes through the `gh` CLI (log in once with
`gh auth login`), so this code never handles a GitHub token.

## Where it runs

It runs on **GitHub Actions** (`.github/workflows/tracker.yml`), so it works while your laptop is off:

- every 20 minutes (at :07, :27 and :47): sync GitHub, record new events, update the sheet, send
  WhatsApp updates;
- daily at 09:00 IST: the digest.

Its database lives on the `tracker-state` branch: restored at the start of each run and saved at the
end. The first run records everything that already happened as history without notifying you. From
then on, each run notifies only what is new.

**Do not run `tick` or `notify` on your laptop as well**: two databases means every message twice.
To look at the data locally, `python -m tracker pull-state` copies the Actions database here; `list`,
`history`, `forks` and `sheet --dry-run` then work on it, and `tick`/`notify` refuse to send from it.

Locally you still use `find` to look for issues and `nudge KEY` for draft replies.

### Repo secrets

Set these in the repo (Settings > Secrets and variables > Actions), or from this folder with
`gh secret set NAME`, which asks for the value so it never appears in your shell history or a chat:

| Secret | For |
|---|---|
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Telegram bot (used first when set) |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN` | Twilio account |
| `TWILIO_WHATSAPP_FROM` | sandbox number, `whatsapp:+14155238886` format |
| `TWILIO_WHATSAPP_TO` | your number, `whatsapp:+91XXXXXXXXXX` format |
| `SHEET_WEBAPP_URL`, `SHEET_SECRET` | Google Sheet web app (see below) |
| `SHEET_VIEW_URL` | optional: sheet link shown in the digest |
| `GH_PAT` | optional: only if the built-in workflow token turns out unable to search |

The workflow sends via Telegram when both Telegram secrets are set, else via WhatsApp (Twilio). With
neither, runs only record events and refresh the sheet. Nothing is lost: everything recorded goes out
in one batch on the first run after a channel is added.

Run it by hand from the Actions tab (Run workflow) or with `gh workflow run tracker.yml`. Tick
"diagnose" to print token and state checks.

### Public repo: what is visible

- The code, the Actions logs and the `tracker-state` database are public. The database holds public
  GitHub activity plus the times you messaged the bot. Secrets are encrypted and masked in logs; the
  workflow also masks your bare phone number.
- GitHub disables schedules in public repos after 60 days without repository activity. The workflow
  re-enables itself daily and pushes state every run, but whether that counts is not confirmed. If
  messages stop, open the Actions tab and check whether the workflow is disabled.
- Scheduled runs can start late when GitHub is busy.

## What you get notified about

Events are detected from GitHub on every `tick`, using GitHub's own timestamps:

| You see | When |
|---|---|
| 📝 You applied for this issue | You commented something like "can I work on this?" (follow-up date included) |
| ✅ Assigned to you | A maintainer assigned you (with the date to open a PR by) |
| ⚠️ You were unassigned | You lost the assignment |
| ❌ Assigned to someone else | Someone else got an issue you claimed |
| 🚀 PR opened | You opened a PR (shows which issue it fixes) |
| 💬 New reply | Someone replied after you got involved. On threads you only follow: maintainers only. Bot comments are reported separately |
| 🛠️ Changes requested / 👍 PR approved | A review landed on your PR |
| 🎉 PR merged / 🚫 PR closed without merge | Your PR's outcome |
| ❌ CI failed on your PR | A check on your open PR's latest commit failed (once per commit) |
| 🤖 Bot comment | A bot commented on your PR, claimed or assigned issue (grouped per update) |
| 📕 Issue closed | An issue you claimed or were assigned was closed |

Follow-up reminders (⏰) repeat while nothing happens: 1st after the threshold, 2nd after twice the
threshold, 3rd and last after three times. The wording escalates from "nudge once" to "move on".

| Reminder | Every (days) | Means |
|---|---|---|
| Claim with no reply | 3 | Nudge, nudge again, then pick another issue |
| Assigned, no PR | 2 | Post an update, open a draft PR, finish or hand back |
| PR with no review | 4 | Ping, ask in chat, work on something else meanwhile |
| Changes requested, no push | 1.5 | Push or reply with a plan |
| Fork with no branch, commit or PR | 1 | Start, or delete the fork |
| Merge conflict | once | Rebase |

Thresholds live in `config.toml`. Forks created before `forks.since` are listed but never nagged about.

Example message:

```
*GitHub update · Thu 10 Dec, 18:30*

✅ *Assigned to you*
vacanza/holidays #4266 · Add Bhutan holidays
by KJhellico · 30m ago
➡️ Open a PR by Thu 17 Dec
https://github.com/vacanza/holidays/issues/4266

⏰ *Reminder 1/3*
vacanza/holidays#4235 · Fix Diwali date for 2027
No review after 7d. Gentle ping.
➡️ Draft reply: python -m tracker nudge vacanza/holidays#4235
https://github.com/vacanza/holidays/pull/4235
```

## Commands

| Command | What it does |
|---|---|
| `tick [--dry-run] [--no-sheet]` | The scheduled run: sync, detect events, update the sheet, send what's new |
| `pull-state` | Copy the GitHub Actions database to this laptop for read-only use |
| `notify [--dry-run]` | Send the daily digest (what needs action today plus suggested issues) |
| `digest` | Print the daily digest |
| `find` | Suggest issues: `no:assignee -linked:pr`, your labels, recently updated |
| `watch add owner/repo`, `watch rm owner/repo`, `watch list` | Edit the repos `find` searches |
| `sync` | Sync issues/PRs and forks without sending anything |
| `list [--all]` | Tracked items by stage |
| `forks` | Your forks and whether you acted on them |
| `history [KEY]` | Event log, for everything or one item |
| `sheet [--dry-run]` | Push the Google Sheet now (or preview it) |
| `nudge KEY` | The current alert for an item and a draft message to post |
| `note KEY text...`, `stage KEY stage` | Manual note / stage override |
| `joined` | Record that you just re-joined the WhatsApp sandbox |

`KEY` looks like `vacanza/holidays#4266`.

## How claims and stages are detected

"Claimed" comes from your comment text: phrases like "can I work on this", "please assign me",
"I'd like to take this", "I'll fix this". A plain question ("which version?") is not a claim. If a claim
is missed, run `stage KEY claimed`: reminders then treat your first comment on it as the claim. If a
comment was wrongly taken as a claim (for example "I'll take a look"), run `stage KEY following` to stop
the claim reminders for that item.

Stages: `claimed` -> `assigned` -> `pr_open` -> `changes_requested` / `approved` -> `merged` / `closed`.
An issue your PR will close shows as `has_pr`.

## Google Sheet

The sheet has four tabs, rewritten on every `tick`:

- **Items**: one row per issue/PR: org, repo, status (colour-coded), when you claimed it, when you were
  assigned, its PR, last reply, your last action, next action and due date, days idle, link, recent
  history, and a **My notes** column. My notes is the only column you should type in: it is kept
  across rewrites.
- **Events**: the full log, newest first.
- **Forks**: every fork, its upstream and status.
- **Orgs**: per org, items, issues claimed, PRs opened, merged and open. Useful for seeing where you
  are becoming a regular.

Setup, about 10 minutes, all done by you:

1. Create a Google Sheet. Open **Extensions > Apps Script**, delete the sample code and paste in
   `sheets/Code.gs` from this folder.
2. Make a secret: `python -c "import secrets; print(secrets.token_urlsafe(24))"`. Put it in `SECRET`
   at the top of the script, and save.
3. **Deploy > New deployment > Web app**. Execute as **Me**, Who has access **Anyone**. Authorize
   when asked, then copy the Web app URL (it ends in `/exec`).
4. Set the repo secrets `SHEET_WEBAPP_URL` (that URL), `SHEET_SECRET` (the same secret) and,
   optionally, `SHEET_VIEW_URL` (the sheet's normal link, shown in the daily digest).
5. Run the workflow once by hand; the sheet fills on that run.

"Anyone" means anyone with the URL can call the script, but it refuses requests without the secret.
The data is public GitHub activity. After editing `Code.gs`, deploy a new version (Manage deployments)
or the old code keeps running.

Not live-tested: the Python side is tested offline, but the Apps Script had no real deployment to
run against when this was written.

## Telegram (default channel)

Free, unlimited, no 24h window and no daily "hi".

1. In Telegram, open **@BotFather**, send `/newbot`, pick a name and a username ending in `bot`.
   It replies with a token.
2. Put `TELEGRAM_BOT_TOKEN=<token>` in `.env`.
3. Open your new bot in Telegram and press **Start**.
4. `python -m tracker telegram-setup` finds your chat id and sends a test message. Add the printed
   `TELEGRAM_CHAT_ID=...` line to `.env`.
5. `gh secret set -f .env -R akshat-005/contrib-tracker` to copy both to the repo.

Anyone who has your bot token can send as your bot, so keep it in `.env` and repo secrets only.

## WhatsApp via the Twilio sandbox

How WhatsApp's rules shape this (from Twilio's docs, checked Dec 2026):

- Free-form messages are allowed only within **24 hours of your last message to the bot**. Outside that
  window the tool **queues** messages and sends them when your next message opens the window.
- The sandbox join lasts **3 days**, then you re-send `join <code>`. Twilio sends no warning, so the
  tracker warns you inside the messages when under 24h remain. It detects your `join ...` messages by itself.
- The sandbox is for testing and is billed at standard rates after the trial free units. Twilio could
  change or retire it. The notifier is a small adapter (`tracker/notify.py`).

**Habit that makes it work: send "hi" to the bot once a day.**

Setup (you do the account steps, nothing needs to be pasted into chat):

1. Create a Twilio account and open the WhatsApp sandbox page in the Console. Twilio's docs say the
   sandbox can only be activated from the legacy Console, so look there if you cannot find it.
2. Note the sandbox number and join code. From your WhatsApp, send `join <code>` to that number.
3. Set the four `TWILIO_*` repo secrets. The workflow switches to WhatsApp by itself once they exist.
4. Send "hi" to the bot, then run the workflow by hand.

Not live-tested: covered by offline tests with a fake HTTP layer only.

## Running it on your own machine instead

Everything also works locally with a `.env` file (copy `.env.example`) and Windows Task Scheduler,
but then messages only go out while the laptop is on. Use one place or the other, never both.

## Limits

- `sync` reads up to 50 issues/PRs you were involved in during the last 90 days.
- Only the last 30 comments per issue (15 per PR) are read. Old events already recorded stay recorded.
- Each reviewer's approval is its own event, so a PR approved by three people sends three blocks.
- `find` makes one search request per watched repo, 2.2 seconds apart (GitHub allows about 30 a
  minute). Don't loop searches by hand: GitHub's secondary limit blocks you for a few minutes.
- No two-way WhatsApp commands (needs an always-on public webhook). Commands stay in the CLI.

## Tests

```powershell
python -m unittest discover -s tests -t .
```

Events, reminders, forks, the WhatsApp message, the sheet tabs and the Twilio window logic are tested
offline with GraphQL-shaped fixtures (`tests/fixtures.py`).
