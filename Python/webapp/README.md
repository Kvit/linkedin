# The contacts webapp

A private web application over the LinkedIn contacts in Firestore, for one
person. It runs on Google Cloud Run as `linkedin-contacts`, behind Google
sign-in (Identity-Aware Proxy, IAP), and is built in stages: each stage adds one
function after the previous one is approved.

It complements the other two ways of working the contacts:

| Surface | Does |
|---|---|
| The notebooks | volume: load the backlog, classify thousands, the bulk intro campaign |
| The Claude agent, through `linkedinmcp` | the daily increment behind code guards |
| **This webapp** | see everything about a contact in one place, filter the whole collection, correct and write by hand |

Design: `docs/superpowers/specs/2026-09-16-contacts-webapp-design.md`.
Plan and stages: `docs/superpowers/plans/2026-09-16-contacts-webapp.md`.

## What it does now (stages 1 to 5 and 8, the Need my answer and My Stars views, and the message box)

| Screen | Path | Shows |
|---|---|---|
| Home | `/` | Total contacts; counts by industry, stage and handling (`none` = unset), each count a link to the Contacts list with that filter applied; the **Get New Contacts** and **Sync Messages** buttons with a panel of their progress and results |
| Contacts | `/contacts` | Every contact, 100 a page: filter, click a column heading to sort, search by name, company or headline; the **Follow-up** column shows what to do next |
| Contact | `/contacts/{doc_id}` | One contact: handling, industry, function, seniority and stage as dropdowns that save at once, the dates beside them; a box to write a message, with **Expand with AI** and **Send**; the follow-up note, and notes; the company and the email addresses; the conversation on every channel as one thread, your messages on the right and theirs on the left, a divider for each day, with buttons to show one channel, and a form to log a call or a meeting; queued messages; the profile summary. **Approve** stores the message for a later send |
| Suggested | `/suggested?show=both\|drafts\|queue` | **Both** (the default), **Drafts** or **Queue**: every `outreach_queue` item in `pending` or `approved` (any kind: reply, follow_up, intro, manual), newest first, then every draft on an `activity` record, newest activity first. **Send approved (N)**, N the approved items, starts `send_messages` with `include_manual: true`: every due approved item, one a minute, at most 50; its progress shows on Home |
| Suggested message | `/suggested/{doc_id}` | A queued message, editable, with **Reject**, **Approve** and **Send**; the draft with **Save**, **Clear**, **Rework with AI**, **Approve** and **Send**; what they did and the conversation. Opens without an `activity` record when a message is queued for them |
| Documents | `/documents` | The files in `gs://rr-recovr-public/marketing/`, newest first: type, size, date, the main link with **Copy**, counted opens, number of sublinks, last open |
| Document | `/documents/{file name}` | One file: its main link with its opens and bot requests, a form that creates a sublink for a label (a person who is not a contact, or a place), every sublink with its opens, and under each link its newest 20 requests |

Every screen's header says when the data was loaded ("data as of", Chicago
time), has a **Refresh** button that reloads every contact from Firestore,
a **Need my answer** button with the number of contacts waiting on you, and a
**My Stars** button with the number of contacts whose LinkedIn conversation is
starred. The Contact screen's dropdowns and Send, the Home screen's two
buttons, and My Stars write; the rest only reads.

**Need my answer** opens the Contacts list narrowed to the prospects, leads and
contacts with no stage who wrote last, on LinkedIn or by email, and wait for
something from you. They wrote last when their newest
message is newer than your newest message, email, call or meeting, or you never
wrote to them. A contact staged
`soft_no`, `reject`, `not_relevant` or `unknown` is left out. A system event,
a deleted message or a blank one does not count as an answer; a post or a file
you shared without text does. Whether they wait is read by `gemini-helium`, once
per message from them, after the stages in Sync Messages and `classify_stages`
(`linkedinmcp/reply_check.py`); the column **Waiting for** says for what. A
contact not checked yet is on the list too, marked "not checked yet". **Optional**
shows those who said something without asking, and **All who wrote last** everybody.
**Dismiss**, on each row and on the Contact screen, takes a contact off the list
until they write again; the Contact screen has **Undo**. Handling makes no
difference: a contact on `exclude` is listed until dismissed. The list is sorted by when they wrote, newest
first; the other filters and the sort still work inside the view, and
**Show all contacts** leaves it. The number is counted when the data is
loaded, so press **Refresh** after a sync or after answering someone.

**My Stars** reads which conversations are starred in LinkedIn now, marks
those contacts in `analysis` (`linkedin_starred: true`), clears the mark on
contacts whose conversation was unstarred since (`linkedin_starred: false`),
and opens the Contacts list narrowed to the marked contacts. A press takes
about 4 seconds: LinkedIn offers no way to ask for starred conversations
alone, or for what changed, so every press reads all 3,350 conversations
(`linkedinmcp/stars.py`). The line above the list says how many conversations
are starred and how many marks were added and cleared. A starred conversation
is matched to its contact through the stored messages, so one whose messages
are not synced yet is reported as matching no contact until after the next
Sync Messages. Opening the view without pressing (a link, the back button)
shows the marks as of the last press, and so does the count in the header.
If the read fails, no mark changes and the line says so.

**The lists** (Contacts, Suggested, Documents) open a row's page in a new
tab, and the row last clicked stays marked in the list, also after a reload
of that tab (`static/selected-row.js`, kept per browser tab). A click on a column
heading sorts the Documents list (latest update on top by default) and a
file's Sublinks table (newest first by default), as on the Contacts list; a
second click turns the order, and a row with no value in that column comes
last. The Suggested list has no day filter: it shows every draft, newest
activity first, also when the contact's activity is years old.
The search box over the Documents list hides, as you type, every file whose
name and type do not hold all the words typed (case ignored, `_ - .` count
as spaces); the words stay for that browser tab, also after a sort
(`static/table-search.js`).

**Documents** lists the bucket folder again on every load, so a file added
to the bucket shows on the next load with no step here; a file removed from
the bucket leaves the list. Each file gets one main link the first time
it is listed (stored with `kind: permanent`), `https://info.paypredict.net/d/<file name in lower case>`, and
any number of sublinks (`kind: custom`), each counted on its own. The links are served by
the outreach service (`GET /d/{token}`, no sign-in): it sends the file itself,
so the recipient's browser never gets a `storage.googleapis.com` address. An
**open** is a request by a person. A `HEAD` request, a request whose
User-Agent names a scanner or a link preview (`OUTREACH_DOCUMENT_BOT_AGENTS`),
a request from a listed part of Microsoft's cloud (`OUTREACH_DOCUMENT_BOT_NETWORKS`:
it opens the links in LinkedIn messages by itself),
and a request without `Accept-Language` are stored as bot requests and not
counted; a reload from the same address within 60 seconds is not a second open. A scanner that
presents itself as a browser from any other network is counted: the stored requests under each link
show the user agent and the time. Links and requests are in the Firestore
collections `document_links` and `document_requests`. Listing needs
`roles/storage.objectViewer` on the bucket for the service account; without
it the page says the bucket could not be listed.

**The conversation** is one list by date: LinkedIn messages, emails, calls and
meetings, each named by its channel, with its line breaks. With more than one
channel, buttons show one at a time. An email shows its subject and a link that
opens it in Gmail; the part it quotes is left out, and the entry says so. What
another person in an email wrote carries their name. All of it is shown and read
for the stage; Claude and the two AI buttons read the newest 20,000 characters.
LinkedIn messages come from Sync Messages. Emails come
from a Claude session that you ask to copy them: this app has no access to
Gmail, and the line under the heading says how far the copy goes. **Log a call
or a meeting** adds your note; **Remove** deletes it again.

**Follow-up.** What to do next, in up to 120 characters; the Contacts list shows
it. **Done** clears it and saves the notes under it. For a person in the tracker
Sheet the note comes from the tracker, at any length, and is edited there; the
page shows the time it was read and a link to the Sheet. To get suggestions, ask
a Claude session to suggest follow-up notes: it saves them with `update_contact`
after your yes.

**Company and email.** Two addresses that you can correct here, and the
tracker's. They decide which emails belong to the contact: after a change the
stored emails are given out again, and a copy that then belongs to nobody is
deleted (Gmail keeps the email). No list and no other page shows an address.

**A contact who is not on LinkedIn** (`add_person` in the outreach service) has
an id that starts with `email.`, no LinkedIn link and no message box.

**Writing a message.** The box above the conversation takes the message
itself, or a note to expand. The count under it is shown in bold past 1,200
characters, the limit the outreach service applies.

- **Expand with AI** sends the box's text as the instruction to Gemini, with
  the contact's classification, whole profile summary and conversation as
  context (the text the stage classifier reads), and puts the message it
  writes in the box; **Undo** brings the note back. It asks for a note
  between two executives in your voice: it takes the points of the note and
  makes one short, coherent message of them, adding no
  call, demo, meeting length, date, price or promise the note does not name. The
  conversation only makes it specific and is never retold, a short note makes
  a short message ("check status" is one or two sentences), one paragraph,
  "Hi" and the first name, no sign-off, no email address or phone number, no
  sales jargon and none of the listed stock phrases ("jump on a call", "just
  following up", "let me know if you have any questions" and others). The line under the box names the
  model version that wrote it and the seconds it took. Nothing is stored.
  The model is `WEBAPP_EXPAND_MODEL`, by default `gemini-4-neon`, at the
  model's own thinking level; about ten seconds. **Rework with AI** uses it too.
- **Send** sends the box's text to the contact at once through Unipile. It is
  refused, with the text kept and the reason shown, when the text check
  fails (empty, too long, a `{slot}` left in; links to any domain pass),
  when handling is `exclude`, when LinkedIn sends are blocked or paused, when
  a message to them is already queued (a pending or approved one offers
  **Cancel it and send mine**, which cancels it only when the send passes
  every other check), when the day's message budget is used, or
  when their LinkedIn id is not known. It asks for a second press, **Send
  anyway**, when their stage is `soft_no`, `reject` or `not_relevant`, or
  when you already wrote to them today and they have not written since.
- **What a send writes:** an `outreach_queue` item `manual:{doc_id}:{token}`
  with kind `manual` and tags `["manual"]`, created before the LinkedIn call
  and settled `sent` with LinkedIn's message id after it; an `action_log`
  row, so the outreach service's 24-hour count includes it; `last_sent_date`
  and `sent_total` merged into `analysis`. The Need my answer count drops at
  once. Then **Sync Messages** starts as if pressed on Home; it stores the
  message in `messages` with `tags: ["manual"]`, copied from the queue item.
  Until then the conversation ends with the message, marked as not stored
  by a sync yet. A Refresh before the sync ends puts the contact back in
  Need my answer.
- **A form sends once:** each page carries a new token, and the item's id
  holds it, so a double click or a resubmitted page sends nothing more.
- **When LinkedIn refuses it** the item is settled `failed` and the page says
  why; a rate limit or a disconnected account also pauses sends, and a
  restriction blocks them, as the outreach service does. When LinkedIn gives
  no clear answer the item is `unknown`, an alert is raised, and the next
  sync marks it sent if the message turns up, failed after 48 hours. Such a
  message is stored with `tags: []`.
- **Approve**, the green button before Send on the Contact screen and the
  Suggested screen, stores the box's text as an `outreach_queue` item
  `manual:{doc_id}:{token}` in status `approved` and sends nothing. It runs
  Send's checks up to the LinkedIn call, except the account's (pauses,
  blocked writes) and the budget; an open item offers **Cancel it and
  approve mine**. On the Suggested screen it also clears the draft and sets
  `suggested_message_approved_at`; while that item is still `approved` the
  page shows it in the Queued message section. The outreach service's
  `send_messages` sends approved items only when called with
  `include_manual: true`, which **Send approved** on the Suggested list
  passes. Deploy `linkedin-outreach` before or with this webapp: an older
  outreach image marks an approved manual item `skipped`.
- **The Queued message section** of the Suggested page shows the contact's
  newest `pending` or `approved` queue item, its text editable. **Send**
  cancels it and sends the box's text now (Send's path, with the item as
  `cancel_item`); **Approve** cancels it and stores the box's text as an
  approved manual item; **Reject** cancels it (`cancel_reason: rejected in
  the contacts webapp`). The new message carries `manual` plus the item's own
  tags. For an item approved on this screen (tag `activity`), Send marks the
  activity record sent and keeps any newer draft; Approve marks it approved
  and Reject puts the text back as the draft, both only when no newer draft
  is stored. An item already sent, cancelled, claimed or another contact's is
  refused with "That message is no longer queued", up to the moment of the
  write. When LinkedIn refuses a Send after the item was cancelled, the
  Contact screen opens with the text and the refusal. Without an `activity`
  record the page opens for any contact with queue items.

**The look.** The colours are the two stains a pathology slide is read in:
hematoxylin blue-violet for your messages and every action but Approve, which
is green, eosin pink-red for
the contact's messages and the Need my answer count. Interface text is
Atkinson Hyperlegible Next and message text is Literata, both loaded from
Google Fonts in the browser, with system fonts as the fallback.

**Buttons on the Home screen.** Each runs process steps on the outreach
service, for real, never as a dry run:

- **Get New Contacts** runs `get_contacts` for up to 10 new connections, which
  views their LinkedIn profiles, takes about five minutes and counts against
  the day's profile limit, then `classify_contacts` on exactly the profiles it
  stored. The panel lists each classified contact with its industry, function,
  seniority and whether it is in a target industry. When nothing was stored,
  nothing is classified.
- **Sync Messages** runs `sync_messages`: it stores the LinkedIn messages newer
  than the last one it synced, cancels queued messages to anyone who replied,
  refreshes the contact stats and stages up to 50 conversations.

One run at a time: both buttons are disabled while a run is going, and the Home
screen reloads itself every 3 seconds, reading the running job each time. The
run advances only while the Home screen is open, so the second step of Get New
Contacts starts when you next open it. The latest run is held in memory, so a
restart or a deploy forgets it; the outreach service still finishes its jobs,
and `get_run_report` there lists them. After a run, press **Refresh** to see
the changes in the lists and counts.

**Filters on the Contacts screen.** Tick one or more values for industry,
function, seniority, stage or handling, choose Any, Yes or No for **Message
Sent** and **Message Received**, and press **Apply**; **Clear** removes them
all. Values ticked in one filter widen it, so industry RCM and Pathology keeps
both; different filters narrow each other, and combine with the search and
the sort, and the sort headings and page links keep them. Each list shows the
values the contacts actually hold, most frequent first; `none` is an unset
value, so industry `none` lists the unclassified contacts.

- **Message Sent**: Yes keeps the contacts you have written to (`sent_total`
  above 0), No those you have not; Any, the default, does not filter.
- **Message Received**: Yes keeps the contacts with at least one readable
  message from them, as the Contact screen's conversation shows it, No those
  with none; Any is the default. This is not the **Replied** column, which
  counts only answers in a conversation you opened: on 2026-09-16, 159
  contacts had written to you and show no replies.
- **Connected**: the date from the fetch queue, set for the connections the
  outreach service found, else the date LinkedIn Helper stored. On 2026-09-16,
  2,806 of 28,675 contacts had one; the column is empty for the rest.

**Editing a contact.** On the Contact screen, Handling, Industry, Function,
Seniority and Stage are dropdowns, Handling first. Choosing a value saves it to
the contact's `analysis` document at once, updates that contact's row in the
in-memory table, and reloads the page with a line saying what was saved. A
write that another website's page sends is refused with 403: the browser's
`Sec-Fetch-Site` header must say the request came from this site.

- **Handling** offers `none`, `exclude` and `manual`. `exclude` or `manual`
  also cancels the contact's pending and approved queued messages, and the
  page says how many; `none` clears the field.
- **Industry, Function, Seniority and Stage** offer the values the classifiers
  use. A value chosen here is marked **set by hand**: the field's name goes
  into the document's `hand_set` list and the time into `hand_set_at`; a stage
  also gets the reason "set by hand". The classification notebooks,
  `classify_contacts` and `classify_stages` then leave that field alone, but a
  new message from the contact, or `classify_stages` with `force`, still
  re-stages them. The outreach service does this from `v2.4.0`, deployed
  2026-09-16.
- **Release** takes the field out of `hand_set`, so the classifiers may change
  it again; the value stays until they do.
- A field without a value shows `none` greyed out. It cannot be chosen, so a
  classification or a stage can be changed here but not cleared.

**How the data is loaded.** At startup the app reads every `analysis` document
(selected fields only, never `summary` or email addresses), every `extracted`
name, headline and connection date, the fetch queue's connection dates, and
every message, email, call and meeting into one table in memory; that took 14 to 17 seconds on
2026-09-16 for 28,675 contacts. Lists, filters, sorting, search and counts work
on that table, so they answer in milliseconds. It is not reloaded on its own:
press Refresh (about 15 seconds; the page waits) after a notebook or the agent
changed contacts. The Contact screen reads Firestore directly each time it
opens, so it is always current.

The load happens inside the startup and inside the Refresh request, never in
the background, because Cloud Run gives a container CPU only while it starts or
answers a request.

## Running it locally, in the dev container

From `Python/`, inside the dev container (see the project's dev container
notes), with the outreach URL read from `linkedinmcp/platform/ids.env`:

```bash
WEBAPP_DEV_USER=vk@pinnacleservice.co WEBAPP_ALLOWED_EMAIL=vk@pinnacleservice.co WEBAPP_OUTREACH_URL=$(sed -n 's/^OUTREACH_URL=//p' linkedinmcp/platform/ids.env) uv run --no-sync uvicorn --factory webapp.app:create_app --host 0.0.0.0 --port 8080
```

It reads the real Firestore database through the local service-account key.
`WEBAPP_DEV_USER` skips Google sign-in and treats every request as that user;
the app prints a warning when it is set, and the deploy script never sets it.
Port 8080 inside the container reaches Windows through VS Code only once the
container has been rebuilt: `forwardPorts` gained 8080 on 2026-09-16, after the
running container was created.

To run the built image on Windows instead, from `Python/` in PowerShell: it
answers at `http://127.0.0.1:8090`, from this machine only, about 15 seconds
after it starts (the contact table loads first). The key is mounted read-only
and is not in the image. The last line stops and removes it.

```powershell
docker build -f webapp/Dockerfile -t linkedin-contacts:build .
$outreach = (Select-String -Path linkedinmcp\platform\ids.env -Pattern '^OUTREACH_URL=(.+)$').Matches[0].Groups[1].Value
docker run -d --name contacts-local -p 127.0.0.1:8090:8080 -e WEBAPP_DEV_USER=vk@pinnacleservice.co -e WEBAPP_ALLOWED_EMAIL=vk@pinnacleservice.co -e WEBAPP_OUTREACH_URL=$outreach -v "$PWD\vk-linkedin-master-service-account.json:/app/vk-linkedin-master-service-account.json:ro" linkedin-contacts:build
docker rm -f contacts-local
```

**A demo with made-up people**, to look at the pages or try the forms: it reads
and writes no real data and sends nothing (`tests/webapp/demo.py`). From
`Python/` in PowerShell; it answers at `http://127.0.0.1:8090`, and what you
change is gone when it stops.

```powershell
docker build -f webapp/Dockerfile -t linkedin-contacts:demo .
docker run -d --rm --name contacts-demo -p 127.0.0.1:8090:8080 -v "$PWD\tests:/app/tests:ro" linkedin-contacts:demo uv run --no-sync uvicorn --factory tests.webapp.demo:app --host 0.0.0.0 --port 8080
docker stop contacts-demo
```

Tests, also in the container:

```bash
uv run --no-sync pytest tests/webapp -q
```

## Deploying

From `Python/` on Windows (Docker and gcloud run on the host, not in the
container), logged in to gcloud as the project owner:

```bash
webapp\deploy.cmd v0.1.0
```

Use a new tag for every deploy. The script builds and pushes the image, turns on
IAP and its service agent, deploys with `--iap --no-allow-unauthenticated` and
exactly one instance, and grants access. Every step changes nothing when it is
already in place, so the same command is the first deploy and every later one.
It ends by printing the service URL.

**Access.** Only `vk@pinnacleservice.co` gets through IAP
(`roles/iap.httpsResourceAccessor` on the service), and the app checks the IAP
assertion itself as well: its signature, the audience
`/projects/<project number>/locations/us-central1/services/linkedin-contacts`,
the issuer, and the email. Anyone else gets a Google "access denied" page or a
403.

**Running now:** `v1.8.0`, revision `linkedin-contacts-00021-ck4`, deployed
2026-12-28 22:10 (UTC) at `https://linkedin-contacts-5czydyxqoa-uc.a.run.app`,
from commit 280a682: the Follow-up column in the Contacts list, and no due date
on the Contact screen. Its application startup took 50 seconds. Before it,
`v1.7.0`, revision `linkedin-contacts-00020-wzg`, 2026-12-28 21:09 (UTC), from
commit 703d5ef: Need my answer lists who waits for something, with
**Dismiss**; Expand and Rework with AI on `gemini-4-neon`; and one conversation
per person (email, calls and meetings, next step, addresses, company column).
Before it, `v1.6.1`, revision `linkedin-contacts-00019-cs6`, 2026-12-28 19:49
(UTC): the Unipile account is chosen by its type, `LINKEDIN` (commit 662e7be). Its
application startup took 22 seconds. Before it, `v1.6.0`, revision
`linkedin-contacts-00018-ph4`, 2026-12-08 17:33 (UTC):
queued messages on the Suggested screen (Both / Drafts / Queue, the Queued
message section with Reject, Approve and Send) and **Send approved**. Before
it, `v1.5.1`, revision `linkedin-contacts-00017-ws2`, 2026-12-08 16:34 (UTC):
the Suggested list without its day filter; `v1.5.0`, revision
`linkedin-contacts-00016-vr4`, 2026-12-08 16:12 (UTC): the search box over
the Documents list; `v1.4.1`, revision
`linkedin-contacts-00015-2s8`, and `v1.4.0`, revision
`linkedin-contacts-00014-2j6`, both 2026-11-26: the Approve button;
`v1.3.0`, revision `linkedin-contacts-00013-qrc`, deployed
2026-11-10 05:54 (UTC): the Documents tab; the Contacts and Documents lists open a row in a new tab
and keep it marked; the Documents list and the Sublinks table sort by a
heading. Its application startup took 30 seconds. Before it, `v1.2.3`,
revision `linkedin-contacts-00012-pm2`, 2026-11-06, a rebuild with the
current `.env`; `v1.2.2`, revision `linkedin-contacts-00011-d2j`, 2026-09-19
03:22 (UTC), 32 seconds: on the Suggested screen, Save, Clear and Send stay on
the page, and a sent message is shown locked;
`v1.2.1`, revision `linkedin-contacts-00010-ncm`, 03:12 (UTC), 28 seconds, the
two tabs, What they did and Our conversation; `v1.2.0`, revision
`linkedin-contacts-00009-wjx`, 2026-09-19 02:05 (UTC), 27 seconds, the first
Suggested screen; and `v1.1.0`, revision `linkedin-contacts-00008-zxd`,
2026-09-17 03:09 (UTC), 31 seconds.

**The deploy needed no console step.** IAP's built-in sign-in admits accounts
of the organization that owns the project, and `vk-linkedin` belongs to the
`pinnacleservice.co` organization. In a project without an organization,
`gcloud run deploy --iap` warns that setup is required: open **Security,
Identity-Aware Proxy** in the Cloud console, configure the OAuth consent screen
when asked, then deploy again.

**If sign-in succeeds but the app answers 403**, the container log names the
reason: `IAP assertion rejected: ... (aud=..., expected ...)` means the audience
differs from the one the deploy script computed.

```bash
gcloud run services logs read linkedin-contacts --region us-central1 --project vk-linkedin --limit 50
```

**Settings** (Cloud Run environment variables; everything else comes from
`Python/.env`, as for the outreach service):

| Variable | Meaning |
|---|---|
| `WEBAPP_ALLOWED_EMAIL` | The one Google account allowed in |
| `WEBAPP_IAP_AUDIENCE` | The IAP JWT audience, computed by `deploy.cmd` |
| `WEBAPP_OUTREACH_URL` | The outreach service's MCP URL, for the Home buttons and the sync after a send |
| `WEBAPP_EXPAND_MODEL` | The Gemini model of Expand with AI; default `gemini-4-neon` |
| `WEBAPP_DEV_USER` | Local runs only |

**Cost.** One instance stays up (`--min-instances=1`) so the contact table is
always loaded; with Cloud Run's default request-based billing an idle instance
is charged at the reduced idle rate.
