# TS API

FastAPI service that connects TeamDynamix (TDX), PCR360 and RingCentral.
Runs in Docker on port 8000 behind the university VIP (VPN only).

## Live integrations

| Route | Called by | Does |
| --- | --- | --- |
| `POST /tdx/webhook/access_request` | TDX PCR access form | Creates an Inquiry in PCR360 **production** |
| `POST /tdx/webhook/project_intake` | TDX project intake form (production) | Creates a Project in PCR360 **production**, copies attachments |
| `POST /tdx/webhook/test_project_intake` | TDX project intake form (sandbox) | Creates a Project in PCR360 test, copies attachments |
| `POST /tdx/webhook` | TDX RingCentral request form (sandbox) | Creates a Service Order in PCR360 test with its SDC workflow, the form's answers in the `RC_*` UDFs and, when the requestor's email is a contact's Primary email, that contact as Requestor; then notes the SO number on the TDX ticket (private comment) and copies attachments |
| `POST /demo/dayoff` | RingCentral SMS workflow | Nurse texts OUT / IN: turns their out-of-office call rule on / off, texts back the result |
| `POST /ringcentral/dnd` | RingCentral workflow | Turns Do Not Disturb on/off |
| `POST /ringcentral/parking_event` | RingCentral SMS workflow (Parking staff) | Turns a Parking event message on/off on queue 46031 **production**, texts back the result |
| `POST /ringcentral/test_parking_event` | RingCentral SMS workflow (testing) | Same, on the OIT Design test queue 98765 |

**These URLs must not change.** The TDX admin builds the forms and owns
the webhook URLs configured in TDX; we can't edit them. Renaming or
moving a live route breaks that integration. If a route needs a new
path, add the new one and keep the old one working.
`tests/test_route_contract.py` fails if a live URL disappears.

Manual testing routes are in `app/api/routes/debug.py`. They are only
available when `ENABLE_DEBUG_ROUTES=true`.

## Webhook security

TDX and RingCentral each have their own shared secret, sent in the
`X-Webhook-Secret` header (or `?key=<secret>` on the URL if a platform
can't set headers; the header is better because URLs are logged).
A wrong or missing secret gets `401` and nothing is sent to PCR360 or
RingCentral.

If a secret isn't set, that caller's routes stay open and a warning is
logged at startup. To turn a secret on without breaking anything:

1. Generate one: `python -c "import secrets; print(secrets.token_urlsafe(32))"`
2. Configure the caller (the TDX web service or the RingCentral workflow)
   to send the `X-Webhook-Secret` header with that value. For TDX this
   is a request to the TDX admin: they add a header to the existing web
   service, and the URL stays the same. Don't use `?key=` for TDX,
   because that changes the URL.
3. Add it to `app/.env` (`TDX_WEBHOOK_SECRET=` or
   `RINGCENTRAL_WEBHOOK_SECRET=`) and run `./deploy.sh`.
4. Submit a test form or text, and check `docker logs` for
   "Rejected ... webhook".

## Reports

`GET /reports/ringcentral/unused-licenses?days=180` downloads a CSV of
enabled RingCentral users with no calls (inbound or outbound) in the last
`days` days (default 180, max 184: RingCentral keeps 184 days of
analytics). Use it to find licenses to reclaim.

Reports are off until `REPORTS_SECRET` is set in `app/.env`, and the
secret is only accepted in the `X-Webhook-Secret` header. The RingCentral
app needs the **Analytics** permission (plus ReadAccounts, which it already
has). From PowerShell on the VPN:

```powershell
Invoke-WebRequest "http://<server>:8000/reports/ringcentral/unused-licenses?days=180" `
  -Headers @{ "X-Webhook-Secret" = "<REPORTS_SECRET>" } -OutFile unused.csv
```

### Phone number audit

`GET /reports/number-audit` downloads a CSV with every phone number found in
PCR360 **production** (phone services, read with `sql.json`; the production
key needs SQL read) or RingCentral, one row each. The **Comparison** column
says where it is in each system, e.g. "PCR360 Available, RingCentral
assigned", "PCR360 Active, not in RingCentral", "Not in PCR360, RingCentral
unassigned". Numbers that agree ("PCR360 Active, RingCentral assigned") are
left out unless `include_matches=true`. The **PCR360 Pool** column is the
number's service pool (Admin > System Tables > Service Pools), so pools never
meant for RingCentral (e.g. RENTAL, ISDN POOL, "Do Not Port to RC") can be
filtered out.

`GET /reports/number-audit/summary` returns just the count per comparison
(JSON), shown on the Swagger page.

"Assigned" = the RingCentral number is on an extension. Numbers are matched
on their last 10 digits. Read-only on both systems; takes 1-3 minutes
because RingCentral rate-limits its number list. Same reports secret and
Swagger Authorize steps as above.

### AT&T number report

`POST /reports/number-audit/att` takes AT&T's number inventory report
(the `UserInvRpt_....xlsx` export, or a .csv) as an upload and returns a
CSV with one row per AT&T number. Its **Category** says where the number is:

- *In RingCentral (moved; AT&T still lists it)*: for the AT&T cleanup
  (737 on the 2026-11-04 report)
- *Not in RingCentral, PCR360 Active / Order Pending / Inactive*: still at
  AT&T, or PCR360 is out of date
- *Not in RingCentral, PCR360 Available*: spare numbers nothing uses
- *Not in RingCentral or PCR360*: nobody tracks it

An **AT&T** column says whether the number is on AT&T's list, and the other
columns are the phone number audit's, so a moved number that PCR360 still
calls Available stands out. With `?all_numbers=true` every RingCentral and
PCR360 number AT&T doesn't list is added as *Not on AT&T list*: the phone
number audit and the AT&T list in one sheet (about 26,000 rows). Numbers
on a RingCentral user extension also get the user's name, department and
**calls** in the last `call_days` days (default 180, max 184, `0` leaves
them out); 0 calls is a license nobody uses, as in the unused-licenses
report. Numbers come from the "Public TN" column (or the first column). `POST /reports/number-audit/att/summary`
returns just the counts. On the Swagger page: Authorize, **Try it out**,
choose the file, **Execute**. Read-only; the file isn't kept, and AT&T
files stay out of git. Takes 1-3 minutes.

### RingCentral company custom rules

The Admin Portal has no export for Company Call Handling > Custom rules,
so `/reports/ringcentral/custom-rules` lists them: one row per rule and
number it's linked to, with enabled, action, where it sends calls
(extension, name, type), schedule and callers. Reading ~400 rules takes
several minutes under RingCentral's rate limits, so it runs in the
background:

1. `POST /reports/ringcentral/custom-rules/run` starts it.
2. `GET /reports/ringcentral/custom-rules/status` shows progress
   (`running`, rules read so far, then `done` or `failed`).
3. `GET /reports/ringcentral/custom-rules` downloads the CSV.

The result is kept in memory until the next run or a redeploy (the last
one stays downloadable while a new run goes). Read-only; reports secret.

## Audit logs (CSV)

Some flows add one CSV row for everything they do, kept per month in
`audit/<log>-<YYYY-MM>.csv` on the server (`tsapi/audit`, mounted into the
container by `deploy.sh`, so it survives redeploys; never in git or the
image, since rows hold staff phone numbers). Times are Eastern. Writing a
row never fails the request; a failed write is logged instead.

- `nurse-dayoff`: every text to `/demo/dayoff`: sender, the text, what it
  was read as, the extension acted on, the rule before and after, the
  outcome (`enabled`, `disabled`, `invalid_command`,
  `phone_not_on_extension`, `extension_not_found`, `rule_not_found`,
  `error`), the reply and whether it was sent.

Download with the reports secret: `GET /reports/audit/nurse-dayoff`
(this month, or `?month=2026-12`); `GET /reports/audit/nurse-dayoff/months`
lists the months. On the server you can also just open the files.

To log a new flow: `audit.record("<log>", COLUMNS, row)` from
`app/core/audit.py`.

## Closing finished PCR access requests

Staff finish a PCR access request (the `/tdx/webhook/access_request` inquiry
in PCR360 production) by ticking **Complete** and setting it to **VOID**.
`POST /jobs/access-requests/close` finds those (voided in the last `days`
days, default 14) and sets each one's **production** TDX ticket (app 2278)
to **Resolved** with a private comment, "Completed in PCR360 (IQ...)", and
no email notifications from us (TDX's own app rules may still send some).

- Tickets already closed (Resolved, Cancelled...) are never touched, so it
  is safe to run again and again. Voided without Complete = left alone.
- A ticket that was ever closed before (by anyone, us included) and is open
  again was reopened, usually by a requester's comment. It is left open for
  a person (`reopened, left open`, and a warning in the log), since PCR360
  doesn't show TDX comments. "Open" from Help Desk routing alone is fine.
- `dry_run` is on by default and only reports what would happen; `only`
  limits a run to one inquiry (e.g. `IQ00000141`). Same reports secret and
  Swagger Authorize steps as the reports.
- PCR360 is only read (sql.json); the production key needs SQL read.
- TDX allows 60 API calls a minute, so it pauses about a second per call
  and waits out a rate limit (429). Tickets seen closed aren't read again
  until the app restarts, so a 60-day run takes ~3 minutes the first time.

To run it on its own every 15 minutes, set `ACCESS_REQUEST_AUTOCLOSE` in
`app/.env` to `dry_run` (log only; check `docker logs` for "Dry run: would
resolve") and then `on`, and run `./deploy.sh`. Default `off`.

## Closing RingCentral requests once their Service Order is complete

The form creates a Service Order directly (it made a Service Request before
2026-12-01: PCR360's API drops UDFs on an SR and can't set them later).

Its description ends in `(TDX <ticket id>)` (older requests were Service
Requests converted in place, SR-000100 -> SO000100, and keep that too). When
staff mark the Service Order **Complete**,
`POST /jobs/ringcentral-requests/close` sets its **sandbox** TDX ticket to
**Resolved** with a private comment, "Service Order SO... completed in
PCR360 (test)". It looks at Service Orders
completed (Complete or Finalized) in the last `days` days (default 14).

Same rules as the access requests above: dry run by default, closed tickets
never touched, reopened tickets left for a person, PCR360 only read, TDX
calls paced. Requests made before 2026-11-30 have no ticket number in their
description and are skipped. To run it every 15 minutes, set
`RINGCENTRAL_REQUEST_AUTOCLOSE` to `dry_run`, then `on` (default `off`).

## Parking event messages

Parking & Transportation can switch a temporary message (football games,
concerts, permit sales...) on and off by text. Callers hear it as soon as
they reach the Customer Service queue (46031), before it rings the agents.

Setup, done once by OIT in the RingCentral admin portal (queue > Call
Handling & Agents > Custom rules), one rule per event:

- Name it `Event - <name>`, e.g. `Event - Football`. The app only touches
  rules named this way; the name after the dash is what staff text.
- Condition: Date and/or Time, weekly, the queue's business hours
  (Mon-Fri 7:30-4:30). An enabled custom rule beats the after-hours rule
  whenever its schedule matches, so don't schedule it all day.
- For different handling at night, give the event two rules:
  `Event - Football - Day` (business hours) and `Event - Football - Night`
  (the rest of the week). `FOOTBALL ON`/`OFF` switches both; RingCentral
  plays whichever matches the time of the call. Their schedules must not
  overlap; a gap falls back to the queue's normal handling.
- Call handling: Ring call queue agents, the event recording as the
  welcome greeting, and the same agents, wait and voicemail settings as the
  queue. **When the queue's routing changes, change every event rule too.**
- Leave it turned off.

Staff text the RingCentral workflow number: `FOOTBALL ON` (any other event
goes off), `FOOTBALL OFF`, `EVENT OFF`, `STATUS` (which event is on, then
every custom rule on the queue with ON/off, one per line, an event's
Day/Night rules shown once as the event; rules not named `Event - …` are
listed but can't be switched by text), `EVENTS` or `LIST` (just the event
messages with ON/off); anything else gets the
list of commands and events. Only numbers in `PARKING_EVENT_SENDERS` are
answered; texts from other numbers are ignored without a reply. The
workflow posts `{"command": <text>, "sender": <phone number>}`.

## Layout

```
app/
  main.py          creates the app and includes the routers
  core/            settings (env vars) and logging
  api/routes/      one module per caller: tdx, ringcentral, health, debug
  schemas/         request body models
  services/        business logic (what each webhook actually does)
  clients/         thin wrappers around TDX, PCR360 and RingCentral APIs
```

Routes only parse the request and call a service. Services hold the logic.
Clients only talk to the outside API. To add a new integration, add a
client, a service and a router, then include the router in `main.py`.

## Configuration

Secrets live in `app/.env` (never committed, never copied into the image)
and are passed with `docker run --env-file app/.env`:

`USERNAME`, `PASSWORD` (TDX), `PCR_API_KEY`, `PCR_TEST_API_KEY`,
`PCR_PROD_API_KEY`, `RC_CLIENT_ID`, `RC_CLIENT_SECRET`, `RC_JWT_TOKEN`.
Optional: `TDX_WEBHOOK_SECRET`, `RINGCENTRAL_WEBHOOK_SECRET`,
`REPORTS_SECRET` (enables `/reports/...`),
`ENABLE_DEBUG_ROUTES` (default off), `LOG_LEVEL` (default `INFO`),
`RC_SMS_FROM_NUMBER` (SMS reply sender for the nurse and Parking texts,
default `+18659741100`, ext 41100, the number the workflows listen on; must
be an SMS number of the RingCentral JWT user, so `RC_JWT_TOKEN` must be
ext 41100's JWT),
`PARKING_EVENT_SENDERS` (comma-separated phone numbers allowed to switch
Parking event messages; empty = nobody),
`ACCESS_REQUEST_AUTOCLOSE` (`off`, `dry_run` or `on`; resolves TDX tickets of
finished PCR access requests every 15 minutes, default `off`),
`RINGCENTRAL_REQUEST_AUTOCLOSE` (same values; resolves sandbox TDX tickets of
RingCentral requests whose Service Order is complete, default `off`),
`AUDIT_LOG_DIR` (CSV audit log folder, default `audit` next to `app`).
On a Windows PC, use `TDX_USERNAME`/`TDX_PASSWORD`: Windows already sets
`USERNAME` to your login, and it wins over `app/.env`.

## Running locally

```bash
uv sync
uv run uvicorn app.main:app --reload --port 8000
```

## Tests

```bash
uv run pytest
```

The tests replace TDX, PCR360 and RingCentral with fakes that record every
call, so they never touch the real systems. They check the exact payloads
sent (including which PCR360 instance, test or prod, each route uses),
the remarks text, the RingCentral day-off flow, and the webhook secrets.

GitHub Actions runs the tests and builds/starts the Docker image on every
push (`.github/workflows/tests.yml`). Check that it's green before
deploying.

## Dependencies

Edit `pyproject.toml`, then refresh the lock file and the pinned list the
Docker image installs:

```bash
uv lock
uv export --frozen --no-hashes --no-dev --no-emit-project -o requirements.txt
```

## Deploying

On the server: `git pull`, then `./deploy.sh` (builds the image, replaces
the `voicerequest` container, follows the logs).
