# JobWatch

Polls Google (via serper.dev) for new job postings on Workday / Greenhouse / Lever / Ashby, checks each
posting's real location, remote status and posting date with the board's own API, and lists the matches.
A tray icon gets a red dot while there are new jobs you haven't clicked, marked Applied, or dismissed.

## Setup
1. Get an API key at https://serper.dev (about 2,500 free searches, then roughly $1 per 1,000).
2. Run once to create the settings file, then put the key in `~/.config/jobwatch/config.toml` under `[search] api_key`.
3. Start it: `cd ~/jobwatch && python3 -m jobwatch`
4. Start at login: `python3 -m jobwatch --install-autostart` (undo with `--remove-autostart`)

## Using it
- Tray menu → **Open job list** opens http://127.0.0.1:8765/ in Firefox. Middle-clicking the icon does the same.
- **Applied** checkbox / **Not interested** button hide a job permanently. Each has a tab with Undo.
- **Filtered out** tab shows what the latest poll rejected, and why.
- Every setting (interval, sites, terms, time window, regions, Portland-area keywords, title keywords) is in
  `config.toml`, with comments. Changes apply at the next poll.
- `~/.local/share/jobwatch/activity.log` records, in plain English, what each scan did. Every line starts with a tag,
  so e.g. `grep '\[removing job\]' ~/.local/share/jobwatch/activity.log` lists every job that left a list, and why.
  Tags: `[scan]` `[search]` `[reading board]` `[refused]` `[new job]` `[matched filter]` `[failed filter]` `[skipped]`
  `[removing job]` `[by you]` `[re-check]`.

## Watched sites (Firefox bookmarks)
- Careers pages in the bookmark folders listed under `[watch] bookmark_folders` are watched directly. Adding or
  removing a bookmark takes effect on the next poll.
- For each site JobWatch finds the job system behind it (Greenhouse, Lever, Ashby, Workday, Workable, SmartRecruiters,
  Recruitee, BambooHR, Teamtailor, Personio, Pinpoint) and reads its full job list every poll. This is free and doesn't wait for Google.
- The first read of a board is a silent baseline. Jobs that appear after that are new.
- Sites with no readable job feed are covered by a batched Google search (`site:a OR site:b …`) every
  `google_fallback_every_hours` (default 6, so about twice a day at ~20 Serper queries each).
- The **Watched sites** tab and `python3 -m jobwatch --sources` show how each site is read.

## Discovered companies
- Every company board (Greenhouse, Lever, Ashby, Workday) that appears in a search result is then read directly: hourly,
  or daily if it has had no title match in 30 days. Free.
- Once a day, wider Google searches look for new companies (`discovery_max_queries_per_day`, default 14 Serper queries).
- On the **Watched sites** tab, paste any job or careers link to watch that company every poll, or Block a company.
- Matching jobs under `max_posting_age_hours` old alert on the first read of a discovered or pasted board.
- A company that has never shown up in a search and hasn't been pasted or bookmarked is not covered.

## Debugging
- `python3 -m jobwatch --check URL…` shows how the filter judges specific job URLs.
- Data: `~/.local/share/jobwatch/jobs.db` (SQLite).
