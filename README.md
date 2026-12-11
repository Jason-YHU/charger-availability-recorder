# Charger availability recorder

Every 10 minutes this repo's scheduled job reads the free Dutch national charger feed
(DOT-NL, run by NDW) and saves **changes** in charger availability to a Supabase database.

**What it records**
- Every fast charger in the Netherlands (50 kW or more, or DC). That covers motorway stops
  (Fastned, Tesla, Ionity, Shell Recharge and others) plus fast hubs in towns.
- Every charger in Amsterdam, including slow street chargers.

A row is written only when the number of free connectors at a location changes.
That keeps the database small, and it is exactly what you need to work out
"how often is this charger busy at 6 PM" and "how long do people stay".

## Setup (about 15 minutes, all in the browser)

### 1. Create the free database
1. Go to https://supabase.com and sign up (signing in with GitHub is easiest).
2. Click **New project**. Name: `charger-recorder`. Make up a strong **database password** and
   save it in your password manager, you need it in step 3. Region: **Central EU (Frankfurt)**.
   Plan: Free. Click **Create new project** and wait a minute or two.
3. In the left menu open **SQL Editor**, click **New query**, paste the whole contents of
   [`sql/schema.sql`](sql/schema.sql), and press **Run**. You should see "Success. No rows returned".

### 2. Copy the connection string
1. At the top of the Supabase project page click **Connect**.
2. Under **Session pooler** (not "Direct connection": GitHub can't reach that one), copy the URI.
   It looks like `postgresql://postgres.abcd1234:[YOUR-PASSWORD]@aws-0-eu-central-1.pooler.supabase.com:5432/postgres`.
3. Replace `[YOUR-PASSWORD]` (including the brackets) with the password from step 1.2.

### 3. Give the connection string to GitHub
1. In this repo on GitHub open **Settings > Secrets and variables > Actions**.
2. Click **New repository secret**. Name: `DATABASE_URL`. Secret: the connection string from step 2.
   Click **Add secret**. (GitHub keeps it hidden; nobody can read it back, not even in a public repo.)

### 4. Start it
1. Open the **Actions** tab. If GitHub asks, click **I understand my workflows, go ahead and enable them**.
2. Click **Record charger availability** on the left, then **Run workflow > Run workflow**.
3. After about a minute the run should show a green tick. Click it to see a line like
   `ok: 140 requests, 60000 locations in NL, 9000 tracked locations, ... changes written`.

From then on it runs by itself every 10 minutes. The run stays "in progress" for about 6 hours; that is normal.

## Checking on it
In Supabase **SQL Editor** you can run:
- `select * from recorder_health;` runs per hour (about 6 per hour is healthy).
- `select * from charger_status_now where is_fast order by available limit 50;` what's free right now.
- `select * from storage_usage;` how much of the free 500 MB is used.

## Good to know
- **Public repo, private data.** The repo should be public so GitHub's scheduled jobs are free
  without limits (a private repo gets 2,000 free minutes a month, and this job needs about 4,300).
  Only the code is public. The data lives in your Supabase database, which is locked to the public
  API (row level security is on), and the password is stored as a GitHub secret.
- **Timing.** GitHub's built-in schedule is unreliable (runs start late or not at all), so each
  workflow run polls every 10 minutes for almost 6 hours and then starts the next run itself.
  An hourly schedule restarts the chain if it ever stops. Every poll is logged in `poll_runs`,
  so any gaps are visible and the analysis can allow for them.
- **Staying switched on.** GitHub pauses scheduled jobs after 60 days without repo activity; the
  weekly "Keep the recorder switched on" job prevents that. Supabase pauses free projects that
  see no activity for a week, but the recorder writes to it every 10 minutes, so it stays awake.
- **Storage.** Check `storage_usage` after the first few days. If it grows faster than about
  10 MB a day, older raw events can be rolled up into hourly averages to stay on the free plan.

## Tables
| table | what's in it |
|---|---|
| `chargers` | one row per location: operator, address, position, max power, fast / Amsterdam flags |
| `connector_groups` | one row per kind of connector at a location (e.g. 4 x CCS 150 kW) |
| `availability_events` | the history: when the number of free connectors changed |
| `latest_state` | the current number free per connector group |
| `poll_runs` | one row per recorder run, for spotting gaps |
| `scan_tiles` | map tiles the recorder fetches (worked out automatically) |

`is_motorway` on `chargers` is left empty for now; it will be filled by matching locations to
motorway service areas.

## Testing locally
`tests/fake_feed.py` is a stand-in for the DOT-NL API. Run it with `python tests/fake_feed.py 8765`,
then `DOTNL_URL=http://127.0.0.1:8765/f DATABASE_URL=... python recorder/poll.py`.
