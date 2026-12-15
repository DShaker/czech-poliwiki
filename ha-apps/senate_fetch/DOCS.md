# PoliWiki Senate fetch

Since 20 November 2026 senat.cz rejects every request from GitHub Actions, so
the nightly site build cannot read the Senate. A home network is not blocked.
This app runs the project's own Senate ingest (`python -m poliwiki senat`) on
the Home Assistant box, at the same 1 request per second, and force-pushes the
resulting senat.cz archive to the `senate-data` branch. The publish workflow
tries senat.cz first and, when it is rejected, replays the newer of its cached
archive and the `senate-data` one (`poliwiki senat --offline`).

Each start is one run (about 5 minutes; the first one a little longer), after
which the app stops. An automation starts it every night. It downloads the
current pipeline code from the repository at every run, so changes to the
Senate ingest need no app update.

If a run fails (senat.cz unreachable or blocked, layout change, GitHub push
refused, expired token), the app creates a persistent notification "PoliWiki:
Senate fetch failed" with the last error line and, if `notify_service` is set,
sends the same message there. A later successful run dismisses the
notification. If the app stops running altogether, the publish workflow goes
red once the newest archive is more than a day old, and GitHub emails you.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `github_token` | (required) | Fine-grained token with Contents read and write on this repository only. |
| `repository` | `DShaker/czech-poliwiki` | Repository to read the code from and push to. |
| `branch` | `senate-data` | Branch the archive is force-pushed to. The workflow reads `senate-data`. |
| `code_ref` | `main` | Branch or tag whose pipeline code runs. |
| `notify_service` | (empty) | Optional extra notify service, e.g. `notify.mobile_app_pixel_9`. |

## Setup

1. **Token.** On GitHub: Settings > Developer settings > Personal access
   tokens > Fine-grained tokens > Generate new token. Resource owner: your
   account. Repository access: Only select repositories > `czech-poliwiki`.
   Permissions > Repository permissions > Contents: Read and write (Metadata:
   Read is added automatically). Choose an expiry and set yourself a reminder;
   an expired token shows up as a failed push notification.
2. **Add the repository.** In Home Assistant: Settings > Apps (formerly Add-ons) > App store,
   menu (three dots) > Repositories, add
   `https://github.com/DShaker/czech-poliwiki`, then menu > Check for updates.
   "PoliWiki Senate fetch" appears under "Czech PoliWiki".
   (Alternative without the store: copy the `ha-apps/senate_fetch` folder to
   `/local_apps/` (older installs: `/addons/`) with the Terminal & SSH app and
   check for updates; it then appears under "Local apps".)
3. **Install** it (Home Assistant builds the image on the box; give it a
   minute or two). On the Configuration tab paste the token into
   `github_token` and, if you want a phone push as well, set
   `notify_service`. Save. Leave "Start on boot" off.
4. **First run.** Press Start and watch the Log tab. It ends with
   `Done: N pages pushed to senate-data`. On GitHub the `senate-data` branch
   now exists with a `FETCHED_AT` file.
5. **Schedule.** Settings > Automations > Create > Edit in YAML, paste the
   automation below and pick this app in the `app` field (its id is
   something like `abcd1234_poliwiki_senate_fetch`; from the store it starts
   with a hash, as a local app with `local_`).

```yaml
alias: PoliWiki Senate fetch
description: Fetch senat.cz for czech-poliwiki before the nightly site build
triggers:
  - trigger: time
    at: "03:45:00"
actions:
  - action: hassio.app_start
    data:
      app: abcd1234_poliwiki_senate_fetch
mode: single
```

03:45 Prague time is before the GitHub `fetch-raw` run (03:17 UTC, so 04:17
in winter and 05:17 in summer), which triggers the site build, so each build
gets that morning's Senate data.

6. **Check the next build.** In the repository's Actions tab, the next
   `publish` run shows the notice "senat.cz via home network" and its summary
   names the archive date. The site footer then says
   "Data Senátu k <date>".

## Notes

- The app only ever pushes to the configured branch, and only after the
  ingest finished and the archive is dated today with at least 100 pages.
  A half-finished run never replaces the previous archive.
- The `senate-data` branch has one commit, replaced every night, like
  `raw-data`.
- It identifies itself with the project's normal user agent. It does not
  disguise itself as a browser.
