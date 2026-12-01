# PCR360 REST API: developer reference (as used by this project)

Condensed from the PCR360 2025.2 wiki, paraphrased. Anything the docs did not confirm is marked "(unverified)".
Client code: `app/clients/pcr360.py`.

## 1. Auth, URL format, headers

Sources:
- https://wiki360.pcr.com/pcr360-wiki/2025.2/api
- https://wiki360.pcr.com/pcr360-wiki/2025.2/api-authentication-permissions

- URL shape: `https://<host>/api/<API_KEY>/<request-type>.<output>`, e.g. `.../api/KEY/servicedesk.json`. Output may be `json`, `php` (serialized) or `xml`. Extra params can go in a query string (GET).
- Our hosts: `pcr360-test.utk.pcr-360.com` (test) and `pcr360.utk.pcr-360.com` (prod). Keys are issued by a PCR360 admin (Admin > API > API Keys). Each key carries permission sets (Services, Equipment, Service Desk, SNMP...) with read/write flags and an expiry date. A key outside its permission or past expiry should be rejected (401/403).
- Anonymous mode (what we use): the key in the URL path is the only credential. Token mode exists (`login.json` with `PCR-AUTH-USERNAME`/`PCR-AUTH-PASSWORD` headers, then `PCR-AUTH-TOKEN` on later calls, `logout.json` to end). We do not use it.
- Because the key is in the URL, never log full URLs (our code logs only payloads/responses; keep it that way).
- Headers:
  - `Content-Type: application/json` makes the API read the POST body as JSON. Without it, params are expected as form/query style.
  - `Pcr-Html-Encoded: TRUE` tells PCR360 to decode HTML-encoded special characters in each parameter value (e.g. `&amp;`, `&lt;br&gt;`). Only set it if values are actually encoded (unverified: whether raw `<br>` in `remarks` renders as HTML either way; our SO sample uses literal `<br>`).
  - `Pcr-Debug-Api: true` adds a debug block echoing the received params. Useful for troubleshooting.
- POST ignores query-string params; everything goes in the body. Field names are case-insensitive; responses use lowercase.
- Paging params (`limit` default 20, `page` default 1) apply to reads.
- Create vs update: no `recid` creates, with `recid` updates.
- The docs mark reading via the per-type endpoints (servicedesk, services, equipment...) as deprecated in favour of the `sql` endpoint. Writes via `servicedesk.json` are not marked deprecated.

## 2. Writing service desk records (POST `servicedesk.json`)

Source: https://wiki360.pcr.com/pcr360-wiki/2025.2/service-desk-api-endpoint

General: JSON body with a `type` field. Lookup values (`csr`, `sdc`, `topic`, `eqp_catalog`) are numeric RECIDs obtained from `GET servicedesk.json?LIST=<LISTTYPE>` (CSRS, EQP_CATALOG, SDTYPES, ...), or for topics the SD_INQTOPICS list.

Success response (write):
```json
{ "status": "success", "page": 1, "count": 1, "total_count": 0, "servicedesk": "SO20160600145" }
```
`servicedesk` holds the new SD number (e.g. `SO...`) or, for child records (remarks etc.), the new RECID. Failure:
```json
{ "status": "failure", "message": "..." }
```
Note HTTP status may still be 200 for a "failure" body (unverified). Check `status` in the body, not only the HTTP code.

### SO (Service Order) - used by `create_service_order` (debug route only; the RingCentral form now creates an SR)
- Required: `type=SO`, `csr` (RECID of the customer service rep).
- `sdc` is optional in our client. The 2025.2 docs list `sdc` only for IN/WO/IQ. On an SO, SDCs live on **actions** (`SERVICE_DESK_ACTIONS.SDC_RECID`, added with `type=ACTION`, `sd_action`, `catalog`, `sdc`), not on the SO itself.
- Useful optional: `description`, `remarks`, `due_date`, `source`, `urgency`, `requestor`, `owner` + `owner_type` (`contact` or `department`), `assoc_proj`, `udf_*` fields.
- `status` may be set to `complete` or `finalize`; finalizing needs `finalized_date` (mm/dd/yyyy) and bills from that date. Completing needs `owner`. Do not set these casually.

### UDF values on create (SO only)
- Send each UDF as a flat key `udf_<IDENTIFIER>` (identifier as in Admin > User Defined Fields, e.g. `udf_RC_ACCOUNT_TYPE`) on the **SO create**; checkboxes take `1`/`0`. Stored on SO-000105 / SO-000106 (test, 2026-12-01). PCR stores text in `VARCHAR_VALUE`, Textarea in `CLOB_VALUE`, Checkbox in `BOOL_VALUE` (the other columns of a row can hold leftovers; ignore them).
- On an **SR create** the same keys are silently ignored (SR-000104), and `type=UDFS` (by `sd_number` or `sd_recid`, any case, `udf_<RECID>` too, with or without `Pcr-Html-Encoded`) answers `{"status":"success","servicedesk":[]}` and stores nothing, on SRs and SOs alike. So the RingCentral form now creates an SO. URL query-string writes fail with "The supplied SD Type is invalid".
- UDFs associated with SD Type Service Order also show on Service Requests in the UI (there is no Service Request choice in the association list). Associations: `USER_DEFINED_FIELDS_ASSOC` (`UDF_RECID`, `ASSOC_TABLE`, `CRITERIA_COLUMN` `SD_TYPE`, `CRITERIA_VALUE` `sd-service-order`).
- **Dropdown UDFs**: the choices are a list type named `UDF_<IDENTIFIER>` (LIST_TYPES / LISTS; Admin > User Defined Fields > the UDF's Dropdown Options tab; the System Tables > List Types grid hides `UDF_` types). The UDF's `DROPDOWN_DATA` must hold that name or the field doesn't show on records at all: the Dropdown Options tab only appears after the first save, so open the UDF again, go to that tab and Save (2026-12-01). The API value is the choice's **LISTS.RECID** (`udf_RC_LOCATION=464` stored "Hybrid"); the choice text or code is silently ignored (SO-000108). `DATA_TYPE` INTEGER, stored in `INTEGER_VALUE`.
- A UDF's type and identifier can't be changed after creation; delete and recreate it (values on records go with it).
- Field order per association: Admin > User Defined Fields > UDF Order > Change Field Order (`USER_DEFINED_FIELDS_ASSOC.UDF_ORDER`).
- RingCentral form UDFs on test (Service Order association, in form order): `RC_EXTENSION` (Dropdown), `RC_EXIST_EXT`, `RC_LOCATION` (Dropdown), `RC_LOCATION_DETAILS` (Textarea), `RC_OUTBOUND_ID`, `RC_DASH_COA`, `RC_ACCOUNT_TYPE` (Dropdown), `RC_QUEUE_LIST` (Textarea), `RC_DESK_PHONE` (Dropdown Yes/No), `RC_DATA_PORT`. Map in `app/services/ringcentral_request.py`; the app reads the dropdown choices with `test_udf_choices`. Production needs the same fields and lists created. (`UDF_RC_YES_NO` on test is an unused leftover list.)

### Requestor (SR)
- `requestor` on an SR create is a `CONTACTS` RECID and fills `SERVICE_DESK.REQUESTOR_CONTACTS_RECID` (SR-000101, test, 2026-12-01).
- An unknown RECID fails the whole create: HTTP 400, `{"status":"failure","message":"The service desk item was not created: ... must reference a valid record in table [Requestor Contacts]"}`. So the RingCentral form retries without it.
- Contact by email: `CONTACTS_EMAILS` (`CONTACTS_RECID`, `EMAIL`, `EMAIL_TYPE_LISTS_RECID` -> `LISTS.CODE` `PRIMARY`). On test every email row is Primary and no email belongs to two contacts (2026-12-01). Test has ~600 contacts, prod ~820, so most requestors won't match.

### SR -> SO conversion
- Converting an SR to a Service Order in PCR360 changes the **same** `SERVICE_DESK` row: `SD_TYPE` goes from `sd-service-request` to `sd-service-order` and `SD_NUMBER` from `SR-000100` to `SO000100` (RECID, description, created date stay; test, 2026-11-30). No link table; find RingCentral requests by type + description. Completing an SO sets status `COMPLETE` and `COMPLETE_DATE`; `FINALIZED` keeps that date (`COMPLETED_RINGCENTRAL_ORDERS_SQL`).

### SR (Service Request) - used by `create_service_request` (RingCentral Request form via `/tdx/webhook`, PCR360 test)
- NOT documented as a write type on the 2025.2 page, but `type=SR` with `csr`, `description`, `remarks` created SR-000073..76 on PCR360 test (2026-11-02). Numbers look like `SR-0000NN`.
- **PCR360 ignores `sdc` on an SR**: SR-000096 was created with `sdc` and got no workflow and no action (test, 2026-11-19). An inquiry created with `sdc` (IQ00000028) does get the SDC's steps in `SERVICE_DESK_WORKFLOW` (`SOURCE_TABLE_NAME = 'SDC_WORKFLOW'`, workgroup set, worker null, no action).
- So for the RingCentral form we copy the SDC's steps ourselves: `sdc_workflow_steps(sdc)` reads `SDC_WORKFLOW` (SEQUENCE, WORKGROUPS_RECID, WORKER_CONTACTS_RECID) with `sql.json`, then `add_workflow_step` posts one `WORKFLOW` per step. The SDC is `DESIGN_SDC`/`DEFAULT_SDC` in `app/services/ringcentral_request.py`. SDCs for SRs have `SDC.SD_TYPE = 'sd-service-request'`.
- `WORKFLOW` write: `{"type": "WORKFLOW", "sd_number": "SR-000096", "sequence": 100, "workgroup": 9, "billable": 0, "status": "PENDING"}` (+ `worker` if any) returned `{"status": "success", "servicedesk": 99}` (99 = the new SERVICE_DESK_WORKFLOW RECID). The wiki lists `sda_recid`/`sda_number` as required; it is not needed for a record-level step. Unlike an SDC-made step, `SOURCE_TABLE_NAME` is null. Check a record's steps with:
  `SELECT W.SEQUENCE, W.WORKGROUPS_RECID, W.WORKER_CONTACTS_RECID, W.SERVICE_DESK_ACTIONS_RECID FROM SERVICE_DESK_WORKFLOW W JOIN SERVICE_DESK S ON S.RECID = W.SERVICE_DESK_RECID WHERE S.SD_NUMBER = 'SR-0000NN'`

### IQ (Inquiry) - used by `create_inquiry` / `test_create_inquiry`
- Create requires: `subject`, `message`, `topic` (RECID from the SD_INQTOPICS list), `email` (unless token auth supplies the user).
- `sdc` = service delivery category/class RECID (we send 6 in prod). Documented only in the IN row as an optional field and as "cannot be updated" on IQ; exact meaning (unverified).
- `csr` for IQ is not listed in the docs for IQ (it is for SO/IN/ES/WO); we send 566 in prod (unverified that it is honoured).
- Update: pass `recid`; `subject`, `email`, `sdc` cannot be changed after creation.
- Note the test inquiry in our code omits `sdc` and `csr`; prod includes them, so the two paths are not equivalent.

### ATTACHMENT - used by `upload_attachment`
- Required: `type=ATTACHMENT`, `files`, and `sd_recid` OR `sd_number` (one of them, not both).
- `sd_number` is the human-readable string like `SO201301080`; `sd_recid` is the internal numeric id.
- Optional: `sda_recid`/`sda_number` to attach to an action rather than the parent record.
- `files`: array of `{ "filename": "x.pdf", "data": "<base64>" }`. Matches our payload.
- Maximum size / allowed extensions: not documented (unverified).

### EQUIPMENT - used by `add_equipment`
- Required: `type=EQUIPMENT`, `qty`, `sd_recid` or `sd_number`.
- `eqp_catalog` (RECID from the EQP_CATALOG list) is required unless the item is cabling or asset equipment (those use `equipment`, `equipment_id` / `asset_tag`).
- Optional: `to_location`, `from_location`, `billable` (1/0), `override_gla`, `expense_type`, `sda_*`.
- Our `VVX_150 = 889` is a catalog RECID, which is instance-specific (test vs prod may differ; unverified).

### Other types in the docs (not used here)
IN (incident: needs `csr`, `prob_code`, `owner`, `owner_type`), ES (estimate), EST_CHARGES / EST_LABOR / EST_EQP, WO (work order), LABOR, GLA, REMARKS, UDFS, WORKFLOW, CHARGES. Also `servicedesk` actions endpoint (`/service-desk-action-api-endpoint`).

## 3. Looking up records

Source: https://wiki360.pcr.com/pcr360-wiki/2025.2/service-desk-api-endpoint

- Documented read form: `GET servicedesk.TYPE.json` where TYPE is `SO` or `IN` (only these are listed), with `LIMIT`/`PAGE`. Searchable fields include `SD_NUMBER`, `SD_TYPE`, `DESCRIPTION`, `OWNER`, `CSR`, `REQUESTOR`, `status`, `DUE_DATE`; the exact filter syntax is not documented.
- `SEARCH=<value>` is documented only for `?LIST=<type>` lookups (partial matching on searchable lists like CONTACTS, EQP_CATALOG). Using `SEARCH=` on plain `servicedesk.json` as our `lookup_sd` does is undocumented (unverified); it may not filter on SD number as intended.
- Read response:
  ```json
  { "status": "success", "page": 1, "count": 1, "total_count": 1,
    "servicedesk": { "item": [ { "sd_number": "...", "recid": "...", ... } ] } }
  ```
  Child collections (remarks, attachments, equipment, ...) are nested lists. Exact casing/nesting of `item` (list vs object) (unverified).
- RECID vs number: each record has an internal numeric `recid` and a string SD number (`SO...`, `IN...`, `IQ...`). Write endpoints accept either as `sd_recid` or `sd_number`. The number is what the create response returns in `servicedesk`.
- What attachment upload expects: `sd_number` must be the bare SD number string (e.g. `"SO20160600145"`), or use `sd_recid` with the numeric id. It must not be the whole lookup JSON. Extract it from the lookup result (`servicedesk.item[0].sd_number`) or, better, reuse the `servicedesk` value returned when the record was created.
- Alternative: query via the SQL endpoint (see below); the docs' recommended read path.

## 4. SQL endpoint (`sql.json`)

Source: https://wiki360.pcr.com/pcr360-wiki/2025.2/sql-api-endpoint

- `POST https://<host>/api/<KEY>/sql.json`, headers `Content-Type: application/json`, `Pcr-Html-Encoded: TRUE`. POST is required (long statements).
- Body: `sql` (required, a SELECT statement), `limit` (default 20), `page` (default 1).
- Read-only: SELECT only.
- Response: `status`, `page`, `count`, `total_count`, `results` (array of row objects; sample shows uppercase column keys despite the "lowercase" statement).
- Works once the API key has **SQL read** (Admin > API > API Keys > Permissions); without it every query returns HTTP 400 "The API key supplied does not allow you to execute queries." (confirmed on test 2026-11-13). `INFORMATION_SCHEMA` queries are allowed, which is the easiest way to find table and column names.
- Useful tables: `SDC` (classifications: `RECID`, `NAME`, `SD_TYPE`), `SDC_WORKFLOW` (steps per SDC: `SDC_RECID`, `SEQUENCE`, `WORKGROUPS_RECID`), `WORKGROUPS` (`RECID`, `NAME`), `SERVICE_DESK` (`SD_NUMBER`, `SD_TYPE`, `CSR_CONTACTS_RECID`), `CONTACTS`, `USERS` / `USERS_ROLES` / `ROLES`.
- Table/column names: see the Data Dictionary (`/pcr360-wiki/2025.2/data-dictionary`). Needs the key to carry SQL read permission (unverified how it is granted).
- Example: `{"sql": "SELECT RECID, CODE, DESCRIPTION FROM CLASSES_OF_SERVICE"}`. This is how Classes of Service (likely what `sdc` refers to, unverified) are retrieved.
- **UDF values** (checked on production 2026-11-24): definitions are in `USER_DEFINED_FIELDS` (`RECID`, `IDENTIFIER`, `LABEL`, `FIELD_TYPE`); values in `USER_DEFINED_FIELDS_VALS` (`UDF_RECID`, `TABLE_NAME`, `TABLE_RECID`, and one of `BOOL_VALUE` / `INTEGER_VALUE` / `VARCHAR_VALUE` / `DOUBLE_VALUE` / `DATETIME_VALUE` / `CLOB_VALUE`). For an inquiry UDF, `TABLE_NAME = 'SERVICE_DESK_INQUIRY'` and `TABLE_RECID` is the **SERVICE_DESK** RECID (not the SERVICE_DESK_INQUIRY row's). The wiki's recommended view `V_UDF` fails on production with "1267 Illegal mix of collations", even for `SELECT *`. The full table list is in the PCR360 UI: Admin > User Defined Fields > Query Builder (Tables panel).
- Inquiries: `SERVICE_DESK_INQUIRY` (`SERVICE_DESK_RECID`, `SUBJECT`, `MESSAGE`, `DATE_RECEIVED`). Status: `SERVICE_DESK.SD_STATUS_LISTS_RECID` -> `LISTS.CODE` (`PENDING`, `VOID`, `FINALIZED`...); `SERVICE_DESK.VOID_DATE` is set when voided.

### Projects (`type=PR`)

Not in the wiki's list of write types, but `type=PR` with `csr`, `description`, `remarks` created `PR-000081` on PCR360 test (2026-11-16). `GET servicedesk.json?LIST=SDTYPES` (send no `Content-Type: application/json` header on GET, or it answers "Invalid JSON") lists `sd-project` = Project. Code: `create_project` (prod) / `create_test_project` (test).

## 5. Errors and status codes

Source: https://wiki360.pcr.com/pcr360-wiki/2025.2/api

| Code | Meaning |
|---|---|
| 200 | Success |
| 400 | Bad data; nothing executed |
| 401 | Permissions do not authorize the operation |
| 403 | User lacks needed permission |
| 404 | Endpoint not found |
| 405 | Operation not allowed |
| 503 | Unavailable, typically maintenance mode |

- Write failures return a body `{"status":"failure","message":...}`. Typical causes: missing required fields (including UDFs required for that SD type), invalid `type`, bad RECIDs.
- No dedicated error page exists; IP restriction behaviour is not documented.

## 6. Gotchas for this project

1. **FIXED 2026-11-10** (test access request now uploads to the `servicedesk` number from the create call). `lookup_sd` (`app/clients/pcr360.py`) returns the full parsed JSON, and per the task notes callers pass that as `sd_number` to `upload_attachment`. That is wrong: `sd_number` must be a string such as `SO2016...`. Extract it (or use the create response's `servicedesk`).
2. **FIXED 2026-11-10** (`lookup_sd` removed; nothing used it after fix 1). `lookup_sd` uses `GET servicedesk.json?SEARCH=...`. The docs show `SEARCH` only for LIST lookups and read types `SO`/`IN` only. Behaviour is unverified; consider `servicedesk.SO.json` with a documented filter, or `sql.json` with `SELECT ... WHERE SD_NUMBER = ...`. It also sends no `HEADERS` and does no status check or `raise_for_status`.
3. `create_service_request` uses `type=SR`, which the 2025.2 page does not list as a supported write type. Verify against `LIST=SDTYPES` on the test instance. (An unsupported type should come back as a failure message listing valid types.)
4. Success is judged by HTTP only: `create_service_request`, `test_create_inquiry`, `add_equipment` use `raise_for_status()` and `create_inquiry`/`upload_attachment` check `>= 400`. A `{"status":"failure"}` body may arrive with HTTP 200 (unverified); check `response.json()["status"]`. `submit_ringcentral_request` now checks for a `servicedesk` number before uploading attachments (502 to TDX otherwise).
5. `create_inquiry` (prod) hardcodes `sdc=6`, `csr=566`, and callers supply `topic`; these are instance RECIDs. `test_create_inquiry` sends neither, so test passing does not prove the prod payload. `csr` is not documented for IQ.
6. `upload_attachment` goes to the **test** instance and `create_inquiry` to **prod**: an SD number from prod will not exist in test. Make sure the record and attachment target the same instance. `add_equipment` uses `_legacy_test_url()` with a different key (`pcr_api_key`).
7. `VVX_150 = 889` is a catalog RECID that may differ per instance.
8. `Pcr-Html-Encoded: TRUE` is sent on all POSTs: user-supplied text containing `&`-entity sequences will be decoded, and literal `<br>` in `remarks` (see `create_service_order`) is intentional HTML.
9. **FIXED 2026-11-10** (all calls use `HTTP_TIMEOUT` from `app/core/config.py`). No timeouts on `requests.*` calls; a hung PCR360 will hang the worker.
10. Logging: `create_inquiry` logs email/payload; `lookup_sd` and attachment logging dump whole responses. Do not log the URL (contains the API key).
11. `requests` `json=` already sets `Content-Type: application/json`; the explicit header is harmless.
12. Attachments + `Pcr-Html-Encoded: TRUE` (seen 2026-11-10 on PCR360 test): `type=ATTACHMENT`, and `files` sent with an SO create, both came back HTTP 500 with PCR360's HTML error page. Likely cause (unverified): the header HTML-decodes every parameter and fails on the nested `files` list. `upload_attachment` now sends only `Content-Type`. The SO is created first, so a failed attachment never loses the SO.
13. `requests` errors include the full URL, which holds the API key. All PCR360 calls go through `_post`/`_raise_for_status`, which raise `PCR360Error` without the URL (`from None`, so the chained exception isn't printed either).
14. **Wiki is wrong here:** creating an IQ returned `"servicedesk":"IQ00000127"` (2026-11-10, prod), an IQ number, not a RECID. Sending it as `sd_recid` failed with "We are sorry. An error occurred."; attachments and remarks now use `sd_number`, like SOs (`pcr360.sd_target`).
15. `type=REMARKS` (`sd_number` or `sd_recid`, `remarks`; the wiki lists only `sd_recid`) is how we add a note after creation, e.g. listing attachments that could not be added. The docs don't say it works on IQ (unverified until tested on PCR360 test).
