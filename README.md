# job-watcher (this repo can be public: it holds no personal data)

Watches company job boards for new strategy, operations and product roles in
the US and Canada, pushes each new one to your phone, and hands the strong ones
to a private resume repo that builds the resume and files the application.

## What it reads

| Source | How often | Notes |
|---|---|---|
| Greenhouse, Lever, Ashby, SmartRecruiters boards | tier-listed and previously matching boards every 10 min; every other board every 30 to 80 min | the companies' own public job-board endpoints |
| Workday sites | tier-listed every 10 min; the rest once every 12 hours | often blocked from GitHub's servers; the daily dataset covers the gap |
| SimplifyJobs internship and new-grad lists | hourly | catches custom career sites (Uber, Google, TikTok and so on) |
| Workable's all-companies feed | hourly | |
| Open daily dataset of about 1.3M postings | daily | iCIMS, BambooHR, Paylocity, Workday boards |
| Adzuna search (optional, free key) | hourly | everything else |

LinkedIn and Indeed are not read: they forbid it and block it.

## How a run works

One workflow, every 10 minutes (`python watch.py auto`): the fast pass always, the hourly
feeds and one Workday slice when an hour has gone by, the daily clean-up once a day. Each
part gets a share of the run's time budget, so one slow system never starves the others.
Which slice of the big lists a run visits comes from the clock, so every board is seen on
schedule whatever GitHub does with run numbers.

A posting alerts once. A board that joins a list later (monthly refresh, a new tier entry)
is baselined on its own, so its backlog never floods the phone. The same role reposted under a
new id within 30 days, or opened in another city within 14 days of an alert, stays quiet.

Strong matches (P1 and P2, and a strong match first seen a few days late while the posting is
under two weeks old) go to the resume repo in two ways: a `repository_dispatch` right away, and
`data/hits.jsonl`, which the resume repo reads on every run, so a dropped run there loses nothing.

Notification levels: P1 loud (a tier-1 company, or a core role posted in the last 6 hours at a
known company), P2 normal, P3 quiet digest.

## Asking the bot

`tools/bot.py` answers `/p1`, `/p2`, `/recent`, `/applied`, `/todo`, `/stats` and `/help` in Telegram. Each
run starts it in the background (step "Bot") and stops it before the next run begins, so it listens nearly all
the time. Statuses come from the `applications.csv` the resume engine pins in the chat. It answers only
`TELEGRAM_CHAT_ID`, confirms each message before answering it (so no run answers twice), pauses while the board
says the resume engine is waiting for a verification code (the engine reads the same queue), and logs only how
long it ran and its error count, because this repository's logs are public. Try an answer locally with
`python tools/bot.py ask "/p1"`.

## Tuning

- `filters.yaml`: what counts as a match, the exclusions, how loud each kind is.
- `tiers.yaml`: companies that ring louder and are checked on every run; `workday_names` maps a
  Workday tenant token (`ms`, `fmr`) to the company so tiering and resumes get the real name.
- `python tools/lists.py add greenhouse <token>`: add a board by hand. The `lists` workflow
  refreshes all lists from the public datasets on the 3rd of every month.
- `python watch.py all --dry-run`: see what would alert, without sending or saving.
- The loop: every run starts the next one ten minutes after it began (`actions: write` on the workflow's own token),
  because GitHub's schedule is unreliable for a new repository; the cron is the backup. To stop it, disable the
  `watch` workflow in the Actions tab; to restart, run it once by hand.
- `python tests/test_watch.py`: the matching, de-duplication and pruning tests. Run it after editing
  `filters.yaml`; the `tests` workflow runs it on every push that touches the code or the rules.

## Secrets and variables (Settings, Secrets and variables, Actions)

| Secret | Needed | What |
|---|---|---|
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | yes (or ntfy) | a Telegram bot |
| `NTFY_TOPIC` | alternative | a long random topic name you subscribe to in the ntfy app |
| `EXCLUDE_COMPANY` | optional | regular expression of companies never to alert, e.g. `^gemini` |
| `RESUME_REPO`, `DISPATCH_TOKEN` | for applications | `you/resume-engine` and a fine-grained token with Contents read/write on that repo |
| `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` | optional | free key from developer.adzuna.com |

| Variable | Default | What |
|---|---|---|
| `TAILOR_MIN_PRIORITY` | `2` | `1`: only P1 matches get a resume; `2`: P1 and P2. Set the same value on the resume repo. |

## Credits

Board lists were seeded from Riley Dorrington's job-board-aggregator (MIT),
the StoreSignal ATS job boards directory (CC BY 4.0, github.com/storesignalhq/ats-job-boards)
and gilmetdinov/ats-job-boards (MIT), then checked board by board.
