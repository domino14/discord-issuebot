# Woogles issue bot

Tag the bot in Discord (usually as a **reply** to someone's bug report) and it:

1. reads the report plus recent channel context,
2. picks the right repo, searches GitHub for duplicates,
3. asks you a question in a thread if anything is unclear,
4. files a clean issue, or comments on the existing one if it's a dupe,
5. optionally asks Claude Code (GitHub Action) to open a PR when you say "fix it".

It runs Claude Haiku 5.5 through the Anthropic SDK's Tool Runner, roughly half a cent per report.

```
You (reply to a report):  @IssueBot file this
Bot (in a new thread):    Filed woogles-io/liwords#1234: "Timer keeps running after resign on mobile".
You (in thread):          also have Claude fix it
Bot:                      Asked Claude for a PR on #1234.
```

## 1. Create the Discord bot

1. https://discord.com/developers/applications → **New Application**.
2. **Bot** tab → **Reset Token**, copy it. Turn **Public Bot** off. Turn **Message Content Intent** on.
3. **OAuth2 → URL Generator**: scopes `bot`; permissions **View Channels, Send Messages,
   Send Messages in Threads, Create Public Threads, Read Message History, Add Reactions**.
4. Open the generated URL and add the bot to your server.

## 2. Get the other two keys

- **Anthropic API key**: console.anthropic.com → API Keys. If you're on Max, claim your monthly
  API credits into the same Console organization.
- **GitHub token**: github.com/settings/personal-access-tokens → *Fine-grained*.
  Repository access: only the repos you list in `config.toml`. Permission: **Issues: Read and write**.
  Issues will be filed as you.

## 3. Configure

```bash
cp .env.example .env                 # paste the three secrets
cp config.example.toml config.toml   # your Discord user ID + repos
```

In `config.toml`, the repo descriptions matter: they're how the agent routes a report.

## 4. Run on the Raspberry Pi

Use 64-bit Raspberry Pi OS (Pi 3/4/5). Docker is easiest:

```bash
curl -fsSL https://get.docker.com | sh && sudo usermod -aG docker $USER   # once, then log out/in
git clone https://github.com/domino14/discord-issuebot && cd discord-issuebot
docker compose up -d --build
docker compose logs -f               # should say "Logged in as IssueBot#1234"
```

It restarts on crash and on reboot. Update after editing code: `docker compose up -d --build`.
After editing only `config.toml`: `docker compose restart`.

**Without Docker** (Python 3.11+):

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
set -a; . ./.env; set +a; .venv/bin/python issuebot.py
```

For always-on, use `issuebot.service` (instructions inside the file).

## 5. Try it safely first

Set `DRY_RUN=1` in `.env` and restart. The bot searches GitHub and drafts everything, but
"creates" fake `DRY-RUN` links instead of writing. Set it back to `0` when happy.

## 6. Optional: email reports to a bot mailbox

Email or forward a bug report, screenshots and all, to the bot's own address; it files the
issue and emails you back the link. If it has a question, or you want to correct it ("wrong
repo, move it to macondo"), reply to its email.

1. Create a new Gmail account just for the bot (don't use your own: the bot reads the whole
   inbox). Turn on 2-Step Verification, then make an app password at
   myaccount.google.com/apppasswords. Put it in `.env` as `EMAIL_PASSWORD`.
2. In `config.toml`, set `[email] enabled = true`, the bot's `address`, and your own address in
   `allowed_senders`. Restart. The log should say "Email intake: checking ... every 60s".
3. Send it a test email. Replies arrive within about a minute.

Anything you write above the forwarded part is your instructions ("file this", "this is for
aerolith"); the forwarded email is the report. "Forward as attachment" works too. It reads up to
4 images per email: big phone photos are shrunk and turned upright, signature logos are
skipped, and HEIC photos aren't supported (it says so in its reply). Reporters' email addresses
are redacted before the agent sees anything.

Only mail from `allowed_senders` that Gmail confirms is genuine (DMARC or DKIM pass for your
domain) is handled. Everything else is ignored with no reply, so faking your From address gets
nothing. Using a provider other than Gmail: set `imap_host`, `smtp_host` and `auth_server`.

## 7. Optional: Claude Code PRs

Copy `github-workflow-claude.yml` to `.github/workflows/claude.yml` in each repo, set your
GitHub username in it, and add the `CLAUDE_CODE_OAUTH_TOKEN` secret (from `claude setup-token`)
or an API key. Running `/install-github-app` in Claude Code does the app + secret for you.
Then add yourself to `pr_user_ids` in `config.toml`.

The bot's comment is posted with your GitHub token, so it triggers the workflow as you.

## How it behaves

- It reads attachments on the tagged message, the replied-to message and linked messages:
  screenshots (up to 4 per request, under 3.75 MB each), text files (including the `message.txt`
  Discord makes from a long paste) and saved emails (`.eml`). It doesn't read attachments
  from general channel history.
- **Repo defaults by channel** (`[channel_repos]` in `config.toml`): a report from #solvers
  goes to macondo, from #aerolith to webolith or word_db_server, anything else (and email) to
  liwords, unless the report is clearly about another repo, in which case the bot says why.
  A linked message counts by the channel it was posted in.
- **Emails in Discord:** besides the mailbox above, you can drop a saved `.eml` file into
  Discord and tag the bot.
- **Wrong repo or a mistake:** in the thread, say "wrong repo, move it to `aerolith`" or "that's a
  dupe of #123, close it". It refiles and closes the original as *not planned*, with a comment
  linking where it went. It only closes issues it filed itself: it marks each issue it files
  with a hidden HTML comment, so issues filed before this feature can't be closed this way.
- Instead of replying, you can paste message links: `@IssueBot https://discord.com/channels/…`.
  It reads the linked message plus a few before it (up to 3 links, same server, and only from
  channels both you and the bot can read).
- Only users in `allowed_user_ids` can trigger it; everyone else is ignored.
- It replies in a thread. For 24 hours, your follow-ups in that thread need no tag.
- It can search, read, create issues, comment and close its own issues. It can't edit,
  label-manage or delete anything, or close anyone else's issues, and it treats quoted
  community messages, attachments and text in screenshots as data, not instructions.
- Bot replies never ping anyone (`@everyone` and user mentions are disabled).
- Sessions live in memory, so a restart forgets open threads; just tag the bot again.

## Files

| File | What it is |
|---|---|
| `issuebot.py` | Discord listener, threads, follow-ups |
| `agent.py` | System prompt, GitHub tools, Tool Runner loop |
| `attachments.py` | Screenshots, text files and `.eml` emails → content for Claude |
| `email_intake.py` | Bot mailbox: polls IMAP, checks the sender, replies by SMTP |
| `github_api.py` | Small async GitHub REST client |
| `config.py` | Loads `config.toml` + `.env` |

## License

MIT, see [LICENSE](LICENSE).
