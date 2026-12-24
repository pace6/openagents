# The Workspace on Erawan Cloud

Pixel Team's Workspace (team.erawan.cloud) runs as one Erawan Cloud app,
`pixelteam-workspace`, in the Pixel Team account. Three files here make it:

- `Dockerfile`: the door (oauth2-proxy), the backend and the web app in one
  image. The web app is built against a placeholder address that `start.sh`
  replaces with `PUBLIC_URL`, so one image serves any address.
- `start.sh`: migrations, the backend and the web app, then the door once the
  backend answers. If any process exits, the app exits and Erawan restarts it.
- `erawan.yaml`: the add-ons (files are in `storage`: Files, below) and its keys.

## Deploy

The GitHub Action **Pixel Team deploy**
(`.github/workflows/pixelteam-deploy.yml`, running
`.github/scripts/pixelteam-deploy.sh`) deploys, and nothing else does. Any
machine asks for a run with pixel-team's `scripts/deploy-workspace.sh`, and
the run (environment `production`, which holds the token and which only
`erawan` may use; no approval since 2026-11-29, the founder's choice):

1. checks out the commit that was asked for (the tip of `erawan` then), and
   refuses one that is not on `erawan`;
2. checks Alembic has one head and no id used twice;
3. reads the live version: a live commit not in the history of the new one
   stops it (a version deployed by hand names none: ask again with
   `--unverified` once a person compared it with `erawan`'s log);
4. `erawan assess`, then `erawan deploy workspace` with the message
   `from pace6/openagents erawan <sha> · …`, the commit first because
   Erawan keeps only about the first 500 characters of a message;
5. waits for `/ready` and counts, in two minutes of the app's log, the
   migrations that ran and the 500s;
6. leaves a result (`pixelteam-deploy.json`) from which the asking machine
   writes the deploy note, moves the issues and announces it.

A rollback is the same run with `action: rollback`. The run's log is public
(this repository is): the script prints counts from the app's log, never the
log.

The token is the environment's secret `ERAWAN_DEPLOYMENT_TOKEN`: an Erawan
personal token named `github-actions`, `--grant deploy --app
pixelteam-workspace`, a year at most. The founder makes it (`erawan token
create`) and renews it; `erawan token rm github-actions` stops every deploy at
once. A copy of the workflow file is on `develop` only so GitHub lists it
(a workflow_dispatch must be on the default branch): change both together.

What the Action runs is, by hand, from a checkout of the `erawan` branch:

```
cd workspace && erawan deploy . --name pixelteam-workspace
```

Not from the GitHub URL: Erawan's repository import refuses a repository with
links in it, and `backend/Dockerfile` is upstream's link to
`backend.Dockerfile`.
The app's env stays from one deploy to the next; set it once (below).
The web container runs the backend, web app and OAuth door together.
`erawan.yaml` requests 0.5 CPU and 512 MiB and caps the container at 2 CPUs
and 2 GiB.

THREADPOOL_TOKENS must equal DB_POOL_SIZE + DB_MAX_OVERFLOW (app/database.py),
and is that sum when unset (app/main.py):
more threads than connections makes every request wait on a 2 s pool timeout
under load. With 10 + 5 and the default 48 threads, the server fell over on
2026-11-30 once a second Mac's agents were polling; raised to 30 + 10 / 40.

The web chat starts its polling fallback while a thread's live connection is
opening. Polling stops when the live connection opens.

## Issue boards on the web

Signed-in workspace admins and owners can edit the due date and assignee
on any issue. The person who opened the issue can also edit the due date.
Creators, assignees, and owners of an assigned bot retain their assignment
permissions.

Dragging an issue updates its status and its position in one transaction.
The Issues list keeps its activity sort. In Kanban, untouched cards start
newest first, and a card can be placed immediately before a destination
card or at the end of a column. The workspace live stream sends an
`issues` wake after commit so other open boards reload the saved order.
Kanban pages each status independently, so closed cards cannot crowd out
open cards. Without a live connection a visible board checks its issue count
and last update time every five seconds. It reloads cards when those change
and every two minutes to catch missed changes. Hidden boards refresh on return.

During the upgrade from v52, clients may briefly reach either backend.
An older node has no board-version endpoint and returns a global Kanban page.
The client can still read the cards and uses status-filtered requests to
reconstruct the per-column page on that node. New drag and edit transactions
take a shared workspace key before card locks to interoperate with v52's
exclusive workspace lock. The per-board advisory lock orders new drags.

This web component has no disk. With sufficient memory quota, Erawan can
surge one new pod and keep the old pod until the new one is Ready. The old
pod then has a three-second preStop for routing changes. This delay is not
a measurement of the time both pods serve requests. With insufficient
headroom Erawan stops the old one first. See the platform's
[`_rollout_strategy`](https://github.com/pace6/erawan/blob/e2e51209d586280432e853c85b94852ad5c42ad2/erawan/src/erawan/k8s_engine.py#L634)
and [preStop](https://github.com/pace6/erawan/blob/e2e51209d586280432e853c85b94852ad5c42ad2/erawan/src/erawan/k8s_engine.py#L545-L558).

## Reactions

`/v1/reactions/catalog` serves the Unicode emoji list used by the web and
Pixel Team app. The reaction API accepts one emoji sequence from that list,
including flags, skin tones and joined emoji. Variations that omit an emoji
presentation selector count toward the same reaction. A reaction on a bot's
message still uses the existing bot wake path. Each person's six quick
reactions are saved under the `quick_reactions` personal setting for their
workspace. The catalog and validator use the vendored
[Unicode 18.0 data](https://www.unicode.org/Public/18.0.0/emoji/emoji-test.txt).

## Link previews

After a room or thread message is delivered, the backend looks up the first
HTTP(S) link in the text. YouTube, X, TikTok, Spotify and Vimeo use their
public oEmbed endpoints first. Other pages can advertise a JSON oEmbed
endpoint in their head. Cards use the oEmbed title, author, provider and
thumbnail fields, with missing fields filled from Open Graph or the HTML
title and description. Every link-preview request (page, oEmbed or thumbnail)
uses `Twitterbot/1.0`, including redirects. Facebook and Instagram skip oEmbed. Provider markup
is discarded. Page, oEmbed and thumbnail fetches use the same
public-address checks, IP pinning and redirect validation as the bot fetch
tool, with separate time and size limits. The card can include a small
server-generated JPEG thumbnail, with no separate request from the viewer.
Successful lookups are cached in Redis for a day, and misses for ten minutes.
The preview is stored on the original message and sent via the live stream.

## Who has read a chat (read receipts)

`GET /v1/read-state/readers?network=&session=` (Pixel Team #155) answers
`{readers: {email: read_at_ms}}` for one room (`session` = its name, to anyone
who may read it) or for the caller's own direct chat (`session` = its
`dm:<address>,<address>` key, to one of its two people), the caller left out.
It reads the same per-person read markers `POST /v1/read-state` keeps for
unread counts; bots keep none. The phone app shows "อ่านแล้ว" from it and asks
again every 10 seconds while a chat is on screen. Nobody can turn it off (the
founder, 2026-12-07).

## Pictures and pages of a chat

`GET /v1/shared-in-chat?network=&kind=picture|media|web` with `channel=` (a room the
caller may read) or `person=` (their own chat with one person, or with a bot as
`openagents:<name>`, Pixel Team #152)
(`app/services/shared_in_chat.py`, Pixel Team #101): what was sent there,
newest first, each with the message it came in, for the phone app's ในห้องนี้.
`web` is the http(s) links written in messages, outside code, with the link
preview's title and picture when there is one. Only chat messages that were
not taken back. `before` takes the `next` of the page above; one page reads
3,000 messages at most. Files are still `GET /v1/files`.

`media` includes pictures and videos from attachments and Workspace file links.
It checks file read access for the current viewer before returning file metadata.

## Files

Authenticated `GET /v1/files/{id}` accepts a single HTTP byte range after the
file access check. A valid range returns 206, an unsatisfiable range returns
416, and a video without a range streams with 200. Local storage seeks to the
offset and object storage receives the range in its GetObject request. Video
bytes keep the existing download disposition and are never gzip-transformed.

`GET /v1/files/{id}/poster` checks the same active-file read permission as
file info before consulting its cache. It returns a small JPEG data URI, or
null if no frame is available. For MP4 it reads the first 2 MiB of movie
data and the index (up to 16 MiB), including an index at the end. Bytes
before the media can add another 16 MiB. The worst-case storage read is
34 MiB plus up to 32 box headers of at most 16 bytes each. The sampler
writes ranges in chunks directly to the temporary file. FFmpeg
gets a seekable temporary descriptor, six permitted video codecs and only
PATH in its environment. The Linux image runs as uid 1000. Each decoder is
limited to 768 MiB of address space, two CPU seconds (three hard), and four
seconds of wall time shared with the storage read. A blocked storage subprocess
is killed at that same deadline. Each worker admits at most two different
files and one job per requester. Successes are cached for ten minutes,
unsupported media for 24 hours and transient faults for one minute. Without
Redis each worker retains up to 32 JPEGs (4 MiB) and 512 negative entries.
Slot ownership follows the authenticated user ID, paired node ID, or shared
workspace credential; a caller-supplied agent name cannot create another slot.
When a slot is occupied the endpoint responds with HTTP 429 and Retry-After.
A successful response with a null image means there is no poster.
Editing markdown writes a new storage object and keeps the file ID and links.
The poster cache follows that object key, including when a video is renamed
to markdown, edited without changing its size and renamed back.

The Dockerfile installs Python dependencies before fetching the signed release
metadata for both Debian trixie and trixie-security. A change to either release
invalidates the Debian package layer. That layer checks that APT read those
same releases and fails unless the installed FFmpeg version is the highest
offered by the two suites for the image architecture.

Chat gallery links recognize the request host and `PUBLIC_URL`. To
recognize other public aliases behind a proxy, set `WORKSPACE_FILE_LINK_HOSTS`
to comma-separated hostnames (including ports when needed).

Uploaded files (and registry artifacts) go through `app/storage.py`. Where
they are kept is the env's choice:

- **S3**, when `S3_ENDPOINT` is set: Erawan's `storage` add-on (RustFS, an
  S3 server) sets it, with `S3_ACCESS_KEY`, `S3_SECRET_KEY` and `S3_BUCKET`
  (`app`); requests are path-style. Keys are `<workspace id>/<file id>/<name>`, the same as on disk.
- **A directory** otherwise: `FILE_STORAGE_PATH` (`/data/files`), which
  needs a disk (`erawan.yaml` `disk: true`).

The Workspace has had no disk since 2026-12-01 (Pixel Team #76), so a deploy
starts the new version before it stops the old one and nobody sees a gap.
With a disk it would go dark for about 20 seconds each time: only one version
can hold a disk, so Erawan stops the old one first.

How the files moved, for another app with a disk: add `storage` to
`erawan.yaml`'s add-ons and deploy with the disk still declared. New files go
to S3; a file S3 lacks is still read from the disk while one is mounted. Copy
the old ones (safe to run twice; deletes nothing), then `disk: false` and
deploy:

```
erawan run --component web <app> python -m app.storage_copy --dry-run
erawan run --component web <app> python -m app.storage_copy
```

Then `erawan disk release --force <app>` gives the old disk back, for good,
once every file is checked in the bucket (the Workspace's: 2026-12-01).

## Keys

| Name | Who sets it |
|---|---|
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | A person, on the app's Secrets tab: the OAuth client "Pixel Team Workspace" in the Google Cloud project Erawan Pixel (pace6.tech, Internal). Its redirect URI is `<PUBLIC_URL>/oauth2/callback`. |
| `DOOR_COOKIE_KEY`, `WORKSPACE_SESSION_SECRET` | Erawan, once, at the first deploy. Nobody sees them. |
| `ROUTER_LLM_API_KEY`, `MESSAGE_ROUTER_API_KEY` | A person: the team's OpenRouter key (the same value in both). |
| `GLANCE_LLM_API_KEY` | A person: an OpenRouter key of its own (`pixelteam-glance`, with a monthly limit). Without it สำคัญตอนนี้ is off. |
| `APNS_KEY`, `APNS_KEY_ID` | A person: the APNs key for `cloud.erawan.pixelteam`. Without them iPhones get no push. |
| `FIREBASE_CREDENTIALS_JSON` | A person: the FCM service account. Without it Android gets no push. |
| `ERAWAN_BUILDER_KEY` | A person: the key Erawan Builder and the Workspace share. |
| `WORKSPACE_SESSION_SECRET_PREVIOUS` | Declared in `erawan.yaml`. The in-cluster Workspace's session secret, recovered on 2026-11-28 and set by a person: the Grok Bot and ChatGPT dot keys given out before the move still verify with it; nothing new is signed with it. Comma-separated if there are ever more. |

## Env

```
PUBLIC_URL=https://team.erawan.cloud
AUTH_MODE=workspace_token
IDENTITY_MODE=standalone
DOOR_EMAIL_HEADER=X-Forwarded-Email
WORKSPACE_SESSION_TTL_DAYS=7
SHARED_TOKEN_NEEDS_PERSON=1
CLOUD_AGENT_WORKERS=4
DB_POOL_SIZE=30
DB_MAX_OVERFLOW=10
THREADPOOL_TOKENS=40
ANALYTICS_ENABLED=0
YUMI_ENABLED=false
ROUTER_LLM_ENABLED=true
ROUTER_LLM_PROVIDER=openai
ROUTER_LLM_BASE_URL=https://openrouter.ai/api/v1
ROUTER_LLM_MODEL=openai/gpt-6-luna
MESSAGE_ROUTER_API=decisions
MESSAGE_ROUTER_MODEL=~typesafe/jev-latest
MESSAGE_ROUTER_BASE_URL=https://openrouter.ai/api/alpha
APNS_TEAM_ID=BYKSV6ZDH3
APNS_TOPIC=cloud.erawan.pixelteam
CHANGBOT_GATEWAY_URL=https://pixelbot.erawan.cloud
ERAWAN_BUILDER_WORKSPACE=<the workspace Erawan Builder opens threads in>
ERAWAN_BUILDER_OWNER=<the person those threads are opened for>
ERAWAN_BUILDER_PROGRESS_URL=https://api.erawan.cloud/v1/builder/workspace/progress
```

Rux set the session lifetime to seven days on 2026-12-04 until refresh tokens ship in #130.

`BOT_SOURCE_DEV_HTTP=on` is for a local Workspace only (Bots that bring
their own routines): never set it here.

`DOOR_ALLOWED_DOMAIN` (default `pace6.tech`) is the Google Workspace domain the
door lets in.

`/app` is the Workspace home behind the sign-in door. It uses the same
membership list as the Workspace frontend's `/` and opens directly when the
account has one workspace. Links back to the list use `/app` on door
deployments so they work even when the public landing page serves `/`.

Signing out clears the browser's Workspace session and calls
`/oauth2/sign_out` to clear the Google door's cookie before returning to the
team site home. Switching accounts from a protected Jam link ends the door
session and returns to that link through Google sign-in.

## What other services expect

- Grok Bot's plugin and ChatGPT dots call `/v1/mcp/grok` and `/v1/mcp/dots/<key>`
  with a connection key. Plugins set up before the move still use
  `pace6.erawan.cloud/v1/…`, which Erawan routes here too. A client whose key
  fails looks for OAuth under `/.well-known/`: the door lets that path through,
  so it gets a plain 404 rather than Google's sign-in page.

- Pixel Bot's gateway reaches the Workspace at its public `https://` address.
- Erawan Builder calls `/v1/erawan/builder` with `ERAWAN_BUILDER_KEY`; the
  Workspace's agent `erawan-builder` calls back at
  `https://api.erawan.cloud/v1/builder/workspace` with the same key.
- Erawan OPS, brought into a room with an operator's key, is called at
  `https://api.erawan.cloud/v1/ops/workspace` (`ERAWAN_OPS_WORKSPACE_URL`
  overrides it).

## Bot mentions in rooms

ChatGPT dots and Grok bots can wake another bot in the same room with an
explicit @mention in either a new post or a reply. Each mention starts a new
addressed request, with no handoff count limit. Pixel Bot, Hermes and Erawan
OPS answers wake the room bots they @mention too (the handle in any case);
those carry the run's depth, so `CLOUD_AGENT_MAX_DEPTH` ends a chain of them. Stopping the room still
suppresses agent-to-agent routing until a person speaks again.

What `workspace_read_thread` gives a Grok Bot or a ChatGPT dot (the thread,
who is in the room, the knowledge base, how to answer) ends by telling it to
close its run with one short line and repeat none of it: a Grok routine's last
message is the notification its owner gets. The routine and subscribe prompts
say the same, for owners who paste them again.

## When a call to a bot fails

Pixel Team #191. This covers the calls that hand a message to a Grok Bot, a
ChatGPT dot, a Hermes, a Pixel Bot or Erawan OPS, and those that hand a prompt
to an AI model: chat, images, audio and Yumi
(`infrastructure/agent_runtimes/bot_call.py`).

- No connection could be made within 10 seconds (a name that does not resolve
  included), or the other side answered 503: the call is made again up to three
  times, after 1, 2 and 4 seconds, each plus up to a quarter at random. A dot's
  and an AI model's is also made again on 429. The room is told only when the
  last try fails.
- The message was sent and no answer came in time (15 s for a Grok Bot, 10 s
  for a dot, 30 s for a Hermes, a Pixel Bot or Erawan OPS): it is not sent
  again, since the bot may be working on it. The room reads "The bot received
  the message but hasn't confirmed it yet." A Grok Bot's or a dot's later reply
  is posted as usual. The run id of a Hermes, a Pixel Bot or Erawan OPS never
  arrived, so the Workspace cannot fetch that run's answer.
- An AI model was sent the prompt and did not answer in time: it is not asked
  again, and the room reads "The AI model didn't answer in time."
- Anything else (any other status, a connection cut part-way) is an error in
  the room at once.

A reaction posts none of these lines. Every 429 is logged as a warning that
starts "bot_call: HTTP 429", with the bot, the provider, the model and the try.
A setup test (Grok Bot, a dot, a model key) tries once. Agents that connect to
the Workspace themselves are not covered.

## Bots start actions themselves

Pixel Team #190 (Ruxo, 2026-12-22): "Bots can talk to anyone in the workspace.
Bots are treated like a human. Everyone can do what they are allowed." A Grok
Bot, a ChatGPT dot and a paired bot (its `pbt_` token on `/v1/mcp/bot`, below)
need no wake for any of this. A Pixel Bot has the tools during a run; to act
between runs its gateway has to keep and use a `pbt_` token.

- `workspace_list_people` lists the team's people with their Workspace ids
  (`users.id`) and the bots this bot may use, by @name. No email is shown. The
  roster a bot gets of a room has the ids too, and a message that calls a bot,
  in a room or a direct chat, comes with its writer's name and id.
- `workspace_post_message` takes a `room` or a `person`: an id, a bot's
  @name, or a name only one of them has. A shared name is refused with the
  ids. A bot may use another bot by the ordinary agent-use rule (its own
  rights and its owner's, the right to act and not only to read), so somebody
  else's private bot is neither listed nor reachable, nor answered by an old
  message id. The receipt says when a message to a bot woke nobody or waits
  for approval.
- `workspace_read_thread` with `person` reads the bot's own direct chat with
  them, and any tool takes the id of a direct message sent to the bot, however
  old. A bot never reads its owner's other direct chats, nor those of an
  earlier bot of its name: they start when the bot, under its present owner,
  took the name (`joined_at`). A request held for approval is not shown to the
  bot it is for until a person approves it. `person` works with no
  other tool, so naming somebody who asked for nothing never acts for them.
- An issue's `assignee` is `asker`, a person's id or an email.

A direct message from one bot to another wakes it as a person's would. An
answer wakes the bot that asked when the Workspace runs it and no person
approves its requests; that one finds the answer in the chat, and a connector
agent in its inbox. Two things end an exchange: an answer carries
the run's depth (`CLOUD_AGENT_MAX_DEPTH`), and after `AGENT_DM_LOOP_LIMIT`
direct messages between two bots within a day with no person writing to either, the next
ones are saved but wake nobody (`services/dm_loop_guard.py`).

## When a bot replies

Pixel Team #72, agreed with the founder on 2026-12-01: with people a bot
talks as it normally would, so a person who addresses it (a question, a
request, a remark or a joke) gets a natural, brief reply. Between bots it
replies only when there is a reason to (answering a question, reporting a
result or that it is stuck, or correcting something wrong), never
acknowledges or thanks a bot, and otherwise posts nothing. (The first version
applied the bot rule to people too, and bots went silent on a person's joke.)
Every text that tells a bot this is in `services/reply_rule.py`:

- Grok Bots, dots and Claude Code over MCP read it in the server's
  instructions, at the end of `workspace_read_thread` and in the routine and
  subscribe prompts. A dot's wake identifies the sender kind with `from_kind`
  and says whether its quote was cut short with `text_truncated`. If the quote
  was cut short or the dot needs more context, it reads the thread before deciding
  whether to reply.
  A Grok wake carries a reference, so Grok reads the thread to learn what was
  said. After delivery, the server ends the wait quietly when the deadline passes
  with no read or reply. A failed delivery posts an error for an ordinary message
  wake. Owners can paste the updated prompt to refresh an existing routine or
  subscription.
- Bots whose answer the server posts (the chat path, assistants, Pixel Bot,
  Hermes, Erawan OPS) have it after their owner's system prompt or in their
  run's context, and answer exactly `NO_REPLY` when there is nothing to say:
  it is never posted (`NO_REPLY` inside a sentence is a reply). A reaction's
  trigger carries its own rule instead. An assistant's empty answer is no
  reply only when the model stopped normally (`finish_reason` "stop"); out of
  tokens, a content filter or a tool loop still asking for tools on its last
  round is posted as an error. A Pixel Bot, Hermes or Erawan OPS run that
  completed with no text posts nothing (it used to post "(… finished without
  a reply)").

## A routine's clock

Pixel Team #175 (founder, 2026-12-08: routines on Bangkok time): a daily
routine's `hour`, `minute` and `days` are on its own timezone's clock,
`routines.timezone`, an IANA name that create and edit (`POST`/`PATCH
/v1/routines`) take as `timezone`. Left out it is UTC, as every routine was
before, so a caller that does not know about it is unchanged. The next fire
is worked out on that clock and stored in UTC (`compute_next_fires_at`): 06:00
Monday in Asia/Bangkok is 23:00 Sunday UTC. The phone app sends
`Asia/Bangkok`; the connector's `workspace_create_routine` and
`workspace_update_routine` take a `timezone` and tell the model to pass the
team's; the web and the connector's lists show the routine's timezone
instead of "UTC".

## Bots that bring their own routines

Pixel Team #182 (founder, 2026-12-10). A bot outside the Workspace (Erawan OPS
first) runs routines in its own system. The Workspace never fires them. It
records which ones the team takes, and the room each one reports to, and posts
each run's message there as the bot. What a routine does and when it runs
belong to the bot. Whether the team takes it, and the room, belong to the team.
The code is in `app/business/bot_routines.py`, its store and adapters in
`app/infrastructure/postgres/bot_routines.py`, and the routes in
`app/routers/bot_routines.py`. The tables come from migration `e110`.

**Pairing.** A member makes a one-time code that lasts 30 minutes:
`POST /v1/workspaces/{id}/bot-pairing-codes {}`. It names no room
(founder, 2026-12-10): the bot joins the team like any bot, in no room, and
goes into a room when somebody adds it there or takes one of its routines into
it. A caller may still name a `room` the bot joins first (the web did until
then). The person pastes the code into the bot's own settings. The
bot redeems it with `POST /v1/bots/redeem {code, agent_name, display_name,
answer_key}`. That adds the bot as an agent, owned by whoever made the code,
and as a member of the code's room if it named one, and returns its token, `pbt_…`, once. The
Workspace keeps only the token's sha256 (`bot_links.token_hash`). A name an
agent had before it was removed is free again.

**A paired bot answers in rooms like any bot** (founder, 2026-12-10: it should
not be a different kind of bot). `answer_key` is the key the Workspace calls
the bot with when people @mention it, the same key a person would paste into
its card. Erawan OPS sends an `eops_` key made for this Workspace. The
Workspace probes it as the card does (`probe_ops`, wired in
`read_composition.py`), then makes the agent a hosted one,
`cloud:erawanops`, with a `CloudAgentConfig` holding the key. From then on it
is the same Erawan OPS as one added with the key: it answers in a room of
operators and joins more rooms like any bot. In a direct message Erawan's door is
told the DM as a room of two (`room_roster.room_facts(direct=True)`, set only
for the ops door): `room` is the DM's conversation id (`dm:human:…,openagents:…`),
`requester_email` and `people` the person the server vouches for. Before
2026-12-11 a DM carried no room, so the door refused every DM ("ตอบเฉพาะ
ผู้ดูแลระบบเอราวัณ"). A refused key is
`400 answer_key_refused` and pairs nothing; the code stays usable. A bot
that sends no key is `bot:linked`: it reports its routines and answers
nothing.

A code made with `{reconnect: agent_name}` from the bot's page re-pairs a bot
that is already linked. It also pairs an agent that is already here under that
name, such as Erawan OPS as a cloud agent with an `eops_` key. Only that
agent's owner or an admin may make one. The agent keeps its kind and settings, and its key unless the bot
sends a new `answer_key`. A reconnect gives
a new token and the old one stops working. Otherwise a name another agent has
is refused with `name_taken`. Redeem errors, in `data.error`:

| Error | Status |
|---|---|
| `invalid_code` | 404 |
| `used_code` | 409 |
| `expired_code` | 410 |
| `owner_gone` | 403 |
| `invalid_name` | 400 |
| `wrong_bot` (with `agent_name`, the bot the code reconnects) | 409 |
| `answer_key_refused` | 400 |

The person who made the code polls
`GET …/bot-pairing-codes/{code}` to see it redeemed.

**The bot's token** opens the bot routes below and, since #190, the bot's
tools at `/v1/mcp/bot`, with the bot's own rights. It is not a Workspace
credential: `resolve_machine_token` and `connection_trust` do not know it.
These routes take `Authorization: Bearer pbt_…`:

- `GET /v1/bot/me` returns the bot's rooms, routines and notices as the team
  chose them. A routine reporting to a person's direct message has `room: null`
  and `direct: true`.
- `DELETE /v1/bot/me` unlinks the bot.
- `PUT /v1/bot/routines {routines: [{key, name, what, schedule: {cron,
  timezone}, next_at, enabled}]}` sends the bot's full list. A routine left
  out is retired. One that comes back keeps the team's choice. Every routine waits
  for the team (`taken: false`, `decided: false`) until somebody takes it into
  a room. Only a bot paired with a code that named a room has its first list
  taken into that room.
- `POST /v1/bot/runs {routine, run_id, due_at, status: ok|failed|missed,
  summary, message}` reports one run. It answers 409 `not_taken` for a routine
  the team left and 404 `unknown_routine` for one never declared. A retry with
  the same `run_id` saves nothing new and posts nothing again. The message is
  posted in the routine's room from `openagents:<bot>`, with `target_agents
  ["__no_response__"]`, so it wakes no agent. A routine taken into somebody's
  direct message posts there instead (`human:<email>`, visibility `direct`);
  once that person is no longer a member, the run is refused with `not_taken`
  and the routine waits for the team again. People get it live and in their
  notifications, like any bot message. The Workspace keeps the latest 20 runs
  of each routine.
- `POST /v1/bot/messages {text, room?, ref?}` sends a message of the bot's
  own, not a routine's report. With no `room` it goes to the direct message of
  the person who paired the bot (`human:<email>`, visibility `direct`); with
  one, only to a room the bot is a member of (403 `not_in_room` otherwise), so
  a bot never walks into a room on its own. The same `ref` sent again posts
  nothing new. Like a run's message it is from `openagents:<bot>` with
  `target_agents ["__no_response__"]`. Answers `{messageId, room, dmOf}`.

A token stops working (401 `revoked`) when the link is disconnected, when
whoever connected the bot is no longer a member, or when the agent is removed
from the Workspace by any door (Manage Agents, the network): the link stays on
record but counts as disconnected, leaves the team's list, and the name pairs
again with an ordinary code (founder, 2026-12-11). A disconnected bot shows
offline and stops answering too (its `CloudAgentConfig` is `disabled`), even
one first added with a pasted key; its messages stay. It can pair again with
an ordinary code, or a reconnect code for one added with a key, and its
routines come back as the team left them; pairing turns its answering back
on, with the new key when it sends one.

**A bot source** (founder, 2026-12-11, design A of `idea/erawan-bot.html` in
pace6/pixel-team) is a place a team brings bots from: Erawan first, connected
once, after which the team ticks the bots that join. The contract is generic,
so another source can use it; nothing in it names Erawan. The table is
`bot_sources` (migration `e111`, which also adds `bot_pairing_codes.purpose`).

1. A member makes a code with `POST …/bot-pairing-codes {source: true}`
   (`purpose = source`; no room, no reconnect). It is pasted into the source
   (on Erawan's ops page, where it asks for a workspace code; the card's hint names no menu of Erawan's, which changes).
2. The source redeems it at `POST /v1/bot-sources/redeem {code, name,
   root_url, key}`. The Workspace first calls `GET {root_url}/bots` with
   `Authorization: Bearer <key>`; a refused or unreachable source is
   `400 source_refused` and nothing is kept, the code stays usable. A bot code
   and a source code do not stand in for each other. A source at a root the
   workspace already has replaces it (the old key is revoked). The answer is
   `{source: {id, name, …}, workspace: {id, name}}`: the source lists its
   connected places by name.
3. `GET {root_url}/bots` answers `{bots: [{agent_name, display_name, what,
   runs: cloud|local, online, answers}]}` (at most 200 are read).
4. Ticking a bot: the Workspace makes a plain code (or a reconnect code for an
   agent already here by that name and not linked), commits it, then calls
   `POST {root_url}/bots/{agent_name}/pair {code}`. The source has the bot
   redeem the code at `/v1/bots/redeem` as above. `200` means it is paired;
   `202` means it pairs later, within the code's 30 minutes. An error is
   `{error: {message, code}}` and is passed to the person as is (502 when the
   source does not answer).
5. Unticking a bot is the bot's ordinary disconnect. Disconnecting the source
   revokes only its key; the bots it brought stay, with their routines.

The Workspace calls a source only at a public `https://` address, through the
same pinned-IP check as link previews (`app/infrastructure/bot_source_door.py`).
`BOT_SOURCE_DEV_HTTP=on` lets it call `http://` and private addresses for a
local test; it is never set on a deployed server. The source's key is kept in
`bot_sources.api_key` and never sent to the web. Erawan's root is
`https://api.erawan.cloud/v1/ops/workspace/v1`.

Routes, as a signed-in member, each with `?network=`: `GET /v1/bot-sources`,
`GET /v1/bot-sources/{source}/bots`, `POST
/v1/bot-sources/{source}/bots/{agent}/pair` (answers `{agentName, paired,
code}`, the code only when it pairs later), and `DELETE
/v1/bot-sources/{source}` (whoever connected it, or an admin).

**On the web**, the Erawan Bot card (provider `erawanops`, titled "Erawan Bot"
by the founder, 2026-12-11) in Manage Agents › Cloud Agents
(`frontend/components/connect/bot-link-setup.tsx`):

- With no source: "Connect Erawan" shows a source code and waits while Erawan
  redeems it. "Pair a single bot with a code instead" keeps the old way: a
  plain code for one bot. An Erawan OPS added with a key and not linked since
  gets "Reconnect with a code".
- Connected: "Connected to Erawan · n bots" with Disconnect, then Select bots:
  each bot the source lists, and each linked bot it does not, with a checkbox,
  its name, on cloud or local, and what it does (or offline). A ticked bot not
  yet here says it joins when you save. A ticked bot that is here shows a
  Routines title and its routines: a checkbox, the schedule and last run, a
  New badge, and where it reports: Room or My chat. Room shows the room
  picker; My chat shows that only you see its reports.
- One Save pairs the newly ticked bots, disconnects the unticked ones (after
  asking), and saves every routine choice; a new routine left unticked counts
  as left. Save waits while a taken routine has no room. A routine with no
  room to go to (the bot joined in none) starts on My chat, so ticking it is
  enough.
- A ticked bot that is here shows "Can do": Answers chat (when the source
  says it answers), its routine count and its notice count. Under Routines,
  Notices has the same rows: a checkbox, the name with Loud when the bot says
  it rings, what it is, New until somebody saves a choice, and Room or My
  chat. The same Save saves them; a new notice counts as changed, so saving
  records the team's choice even when nobody touched it.

Erawan OPS pairs only with a code (founder, 2026-12-10): Erawan no longer
makes an `eops_` key by hand, so the card has no key form; the Workspace
still accepts the key the bot sends as `answer_key`.

**The team** uses these routes, as a signed-in member:

- `GET /v1/bot-routines?network=` lists the linked bots, each with its
  routines and their last run.
- `PATCH /v1/bot-routines/{bot}/{key}?network= {taken, room}` takes or leaves
  a routine, or moves it to another room. The bot joins that room.
  `{taken, dm: true}` sends its reports to the caller's own direct message
  with the bot instead (Pixel Team #183, founder 2026-12-11,
  `idea/routine-dm.html` design B): only your own direct message can be
  chosen, and the store keeps it as the room `dm:<sorted sides>`. The team's
  list shows `room: null` and `dmOf: <email>`, so others see whose chat it
  reports to, never the messages. A routine whose person left shows as
  waiting.
- `GET …/{bot}/{key}/runs` lists a routine's runs.
- `DELETE /v1/bot-links/{bot}?network=` disconnects the bot.

Only whoever connected the bot, or an admin or owner, may take, leave, move or
disconnect.

**Notices** (founder, 2026-12-20, `idea/bot-notices.html` in pace6/pixel-team).
Besides answering and its routines, a bot sends messages when something
happens: a system alert, a refused deploy, a payment. A notice is one kind of
such message. The bot declares what it sends, and the team chooses where each
kind goes, so nothing about the destination is written into the bot. Together
with `answers` from the source and its routines, the notices are the bot's
spec: what the team sees it can do when it connects it. The tables are
`bot_notices` and `bot_notice_sent` (migration `e112`).

- `PUT /v1/bot/notices {notices: [{key, name, what, loud}]}` sends the bot's
  full list, in the order it shows. As with routines, one left out is retired
  and one that comes back keeps the team's choice. Unlike a routine, a new
  notice is taken at once, into the direct message of whoever connected the
  bot, so nothing is lost before anybody looks. It shows as new (`pending`)
  until somebody saves a choice for it. `loud` is the bot's word that the
  notice should ring; the Workspace shows it, it changes nothing in delivery.
- `POST /v1/bot/messages {text, notice, ref?, summary?}` sends under a notice.
  It goes where the team chose, never to a `room` the bot names (400 with
  both). It answers 404 `unknown_notice` for a notice never declared and 409
  `not_taken` for one the team left, so the bot can tell somebody another way.
  A notice going to a person who is no longer a member, or to a room the bot is
  no longer in, goes back to the direct message of whoever connected the bot
  and shows as new again. The same `ref` sent again posts nothing. The
  Workspace keeps the latest 20 of each notice with their `summary` (the text's
  first line when the bot sends none).
- `GET /v1/bot/me` carries `notices: [{key, name, loud, taken, room, direct,
  decided}]`.
- The team: `GET /v1/bot-routines` gives each bot `notices: [{key, name, what,
  loud, taken, room, dmOf, pending, lastSent}]`; `PATCH
  /v1/bot-notices/{bot}/{key}?network= {taken, room}` or `{taken, dm: true}`
  chooses, with the same rights as a routine; `GET
  /v1/bot-notices/{bot}/{key}/sent?network=` lists the latest. A notice turned
  off does not come to this Workspace; what the bot does with it otherwise is
  the bot's (Erawan OPS still keeps it in its own memory).

## Keys in a bot's progress

Pixel Team #174: a connector posts each tool call as a status line
(`Bash › curl -H "Authorization: Bearer …"`) and the model's reasoning as
thinking, as the model wrote them, and everyone in the room reads them on the
web and the phone. Two places mask keys in them now:

- The connector (`sendStatus`, `sendThinking` in `adapters/base.js`) masks
  this agent's own secrets by value: its workspace token and every variable of
  its environment whose name says key, token, secret, password or auth. Only
  by value, so prose that names a variable stays as written. It reaches a
  machine with the next connector it installs.
- The server (`services/secret_redaction.py`, called from
  `payload_without_credentials` on every posted message) masks anything shaped
  like a key in `status` and `thinking` text before it is stored: provider
  prefixes (`sk-`, `ghp_`, `erw_…_`, `AKIA`, `AIza`, JWTs), `Authorization`
  and `Bearer` values, `NAME=value` where the name says key, token, secret or
  password, `key: value`, a password in a URL, `?api_key=`, and long runs of
  hex or base64. A bot's answer (`chat`) is stored as written: it is what the
  bot chose to say. Migration `e109` ran the same rules once over the
  progress stored before (founder, 2026-12-08), writing only the rows they
  change; the phone app masks steps on display too, for a server not yet
  past it.

## Send to assistant

A workspace member can send a room message with a private note to a bot they
own that is already in the room. The bot reads the original message, up to
19 messages before it and 10 after it. Attachment access follows the source
file's permissions. Any visible reply goes to the owner's DM with the bot.
`NO_REPLY` records a silent outcome.

The source room shows a chip with the bot's display name and delivery state.
An unread note shows as pending until the room expires or closes, then as missed.
The workspace stores the note and keeps the temporary room in Redis. It
expires after 10 minutes of inactivity following a read, with a two-hour
limit from the time of sending. Hermes and Pixel Bot confirm delivery on
successful run completion. Other bots confirm when they receive the note.
A failed Pixel Bot or Hermes run reports the error in the DM and the member
can send the note again. A delivered note can be sent to a different eligible
bot. If Redis is unavailable when an inbox page contains a virtual note,
the request returns 503 so the connector can retry from the same cursor.

## What a bot knows of its other rooms

A bot answering in one room can look at the others it is in
(`services/bot_rooms.py`): `workspace_room_activity` (what was said lately
in each, for "what went on today"), `workspace_read_room` and
`workspace_search_rooms`. Grok Bots and dots have them over MCP; Pixel Bot
and Hermes reach them through `/v1/bot-tools` with their run's reference,
by the same `workspace_issue` tool, as they reach the knowledge base's
tools (below). Only rooms the
bot has joined, never a direct chat, and only those the asker (the
reference's sender) may see: a public room for anyone in the team, a
private room for its members only. A guest learns nothing of other rooms.

## A bot and the knowledge base

A bot searches and reads the team's knowledge base, and when asked, writes
to it (`services/bot_knowledge.py`): `workspace_search_knowledge`,
`workspace_read_knowledge`, `workspace_create_knowledge`,
`workspace_update_knowledge` and `workspace_delete_knowledge`. Grok Bots and
dots have them over MCP; Pixel Bot and Hermes through `/v1/bot-tools`.

- An entry a bot creates is its own (`owner` `openagents:<bot>`) and public.
  A bot cannot change who sees an entry. An edit's `content` replaces the
  whole text; a delete is the same soft delete as on the web.
- A bot edits or deletes what it may act on itself. A bot other people can
  call does not inherit its owner's access, as for reading, so nobody in a
  room can have it change the owner's private entries.
- A bot puts an entry in a folder that is not there yet with `create_folder`
  true on `workspace_create_knowledge` or `workspace_update_knowledge`
  (Pixel Team #67): the folder, and any folder above it, is the same row a
  person's "New folder" makes (`knowledge_write.make_folder`), so the web and
  the app show it alike. An existing folder is reused whatever its letter
  case. It takes the bot's owner being a member of the team (not a viewer or
  a guest), as the web asks of a person; a bot with no owner makes none.
- The writes go through `services/knowledge_write.py`, which the REST API
  (`routers/knowledge.py`) uses too: the same size limit, existing folder,
  unique slug, `act` right and refused decision logs. Each emits the
  `workspace.knowledge.*` event the web's knowledge pages refresh on.

## Knowledge folders and the trash

Pixel Team #68 (the app's new knowledge page) asked for these; golf and the
founder settled how they behave on 2026-11-30.

- `PATCH /v1/knowledge-folders` `{network, path, new_path}` renames or moves
  a folder: its subfolders and its entries (those in the trash too) move with
  it in one commit. Refused with 409 when another folder already has the new
  name, letter case aside (changing only the case of its own name is fine),
  400 into itself, 404 when the new parent is missing, and 403 when the caller
  may not act on every live entry in it, private ones included ("You cannot
  change N of the entries").
- `DELETE /v1/knowledge-folders?network=&path=` deletes an empty folder and
  the empty folders in it. A folder with any live entry in it, whoever can see
  it, is refused with 409: entries are deleted one by one first (the
  founder's choice). Both take a member, not a viewer, as creating does.
- The trash is `GET /v1/knowledge?status=deleted` (what the viewer may read;
  `updated_by` and `updated_at` say who deleted it and when).
  `POST /v1/knowledge/{id}/restore` `{network}` brings an entry back with the
  `act` right, as deleting takes, and makes its folder again if it is gone.
- A deleted entry keeps its slug, and `unique_slug` counts the trash: the
  table's unique `(workspace_id, slug)` holds there too, so a new entry named
  like a deleted one used to fail with a 500.
- Bots have no folder tools; they change folders only through entries.

## A bot and the team's Files

Pixel Team #70. Every bot the Workspace serves tools to (Grok Bots, dots and
Claude Code over MCP; Pixel Bot and Hermes through `/v1/bot-tools`) works in
Files (`services/bot_files.py`) with four tools (and, over MCP, attaches
files to its posts: A bot's message with files, below):

- `workspace_list_files`: the folders and files in one folder (or the top
  level), every file under it with `recursive`, or the trash with `trash`
  true (each entry's `trash_id`).
- `workspace_read_file`: as before for a file attached to the waking
  message (the sender's rights), and now any file in Files by `file_id` or
  `path` (the bot's rights). Through `/v1/bot-tools` a photo is not sent:
  that answer is text only.
- `workspace_upload_file`: one of `text`, `base64` or `url` into `folder`
  under `name`. A folder Files does not have is refused unless
  `create_folder` is true; an existing one is found whatever its letter case.
  A taken name gets "(2)", never overwritten. The file is the bot's
  (`openagents:<bot>`); `visibility` public or private, else it follows the
  room the bot was asked in, as a file a person puts into a thread does.
  With no `folder` it goes where a file sent in that chat goes (Where a
  chat's files go, below), never the top level (Pixel Team #149, #151).
- `workspace_manage_files` with `action`: `create_folder`, `move` (a file or
  a folder, by `path` or `file_id`, `to` its new path: rename or move),
  `trash` and `restore` (`trash_id`). No purge: nothing a bot does deletes
  for good.

One tool for the four organising actions rather than four tools: they take
the same arguments, and every tool listed costs every bot's context on every
run. Read and upload stay apart because their arguments and answers differ.

The changes go through Files' write operations (`business/file_writes.py`),
which `routers/files.py` uses too: the same size limit (`MAX_FILE_SIZE`), safe names, the URL
download's checks (no internal address, no web page), the "(2)" rule and the
trash. Who may: the bot's rights in the access model, which include its
owner's unless other people may call the bot (as for the knowledge base).
It changes Files only while its owner is in the team, any role, since the
web asks a person no more to upload, make a folder or use the trash; and it
moves, trashes or restores only records it may act on (a folder: every
record in it), the right deleting one file takes on the web.

The web's routes that change records take the same rights since Pixel Team
#71 (before, the folder rename and delete, trash, restore, purge and upload
with `on_conflict=replace` checked only that the caller was in the team): a
file the caller may not read answers as if it were not there (404, or
`not_found` in a trash or restore list), one it may read but not act on is
refused (403), and a folder or a trash entry with one such file in it,
whoever can see it, is refused whole with nothing changed. A replace over a
file the caller cannot see gives the upload the next "(2)" name instead. A
`.keep` never blocks: it is the folder, not a file.

## Where a chat's files go

Pixel Team #151, `services/chat_files.py`. A file sent with a bare name (a
photo in a room, a bot's upload with no `folder`) goes to the chat it was
sent in, on the day it was sent, under its own name:

- a room: `chat/<the room's title>/<YYYY-MM-DD>/<name>`;
- a one-to-one chat: `chat/<a> กับ <b>/<YYYY-MM-DD>/<name>`, the two names in
  the order of their addresses, so both sides share one folder. The app
  names the other side with `dm_with` on `POST /v1/files` (`human:<email>`,
  `openagents:<bot>` or an email; someone not in the team is ignored); a bot
  asked in a one-to-one chat uses the person who wrote, and a private note
  to a bot is its owner's chat with it;
- anything else: `people/<email>/<YYYY-MM-DD>/<name>`, the sender's, or for
  a bot the person who asked it, else its owner.

The day is Bangkok's. A taken name gets "(2)", as everywhere in Files; a
name with a folder in it goes where it says. A room keeps one folder: its
files are found by `channel_name`, a second room with the same title gets
"(2)", and renaming a room (by hand, or its first message's title) moves
its folder to the new title (`follow_room_folder`, the Room folder bridge). The path is only where a
file shows in Files: who may read it is unchanged, and Files lists a folder
only to someone who may read a file in it, so a private room's title is not
shown to the rest of the team. Files saved before 2026-12-07 stay where
they were (`people/<email>/<stamp>_<name>`, `uploaded_files/…`).

## A bot's message with files

Pixel Team #66. `workspace_post_reply` and `workspace_post_message` take
`files`: a list of file_ids or paths in Files, found as `workspace_read_file`
finds them (the bot's rights, which include its owner's unless other people
may call the bot; one it may not read is answered as one that is not there).
A new picture goes up with `workspace_upload_file` first and is attached by
the file_id it returns. The message carries them as `payload.attachments` in
the web composer's shape (`fileId`, `filename`, `contentType`,
`url` `/v1/files/<id>`), so the web and the app show them as a person's,
photos as pictures. Text may be empty: the message's text is then the
files' names, as a person's files-only message has, and the web and the app
hide it under the files. Grok Bots, dots and Claude Code over MCP have the
field; Pixel Bot has it once its gateway takes `/v1/mcp/bot` (A bot run's
tools over MCP, below). Hermes and a gateway that has not opted in have no
post tool: the server posts their answer, which is text only, and their tool
(`workspace_issue`, through `/v1/bot-tools`) takes text, base64 or a URL, not a
path. Their note (`bot_issues.run_note`, `tool_only`) tells them never to say
a file was sent before the upload answers, and never to ask a person to find a
file on their computer.

- Only in a room the bot is in (a reply into a room it has left is refused
  when it carries files), and a file over `MAX_FILE_SIZE` is refused, as the
  web's upload refuses it. The web limits neither the type nor the count.
- Everyone who reads the post must be able to open each file: a public file
  (or one that follows a public room) goes anywhere; in a public room
  nothing narrower; in a private room only a file each of its people (its
  participants and its owner) may read; in a direct message, one the person
  answered may read. The web has no rule to copy here, because its composer
  attaches only a file it uploads into the room at that moment, which has the
  room's readers by construction; so a narrower file is refused with the
  reason, and the bot is told to save it into the room and attach that.

## A bot run's tools over MCP

`POST /v1/mcp/bot` (`routers/bot_mcp.py`, 2026-12-04) serves the tools
`/v1/bot-tools` serves, plus `workspace_post_reply`, over MCP to a run we
start (Pixel Bot through its gateway), so it has what Grok Bots and dots have:
the founder asked for one MCP every bot uses. The same MCP as `/v1/mcp/grok`:
stateless streamable HTTP, one JSON-RPC message per POST, GET 405.

- The credential is the run's own signed reference
  (`bot_issues.run_reference`: the bot, room, sender, message and depth, 35
  minutes) as `Authorization: Bearer`. The tools take no `reference`
  argument. `initialize`, `ping` and `tools/list` need no token: the gateway's
  bot lists its tools when it starts, before any run, and the list holds no
  data.
- The gateway opts in with `"mcp": true` in `GET /v1/agent/capabilities`; then
  each run's start carries `"mcp": {"name": "workspace", "url":
  "<PUBLIC_API_BASE>/v1/mcp/bot", "headers": {"Authorization": "Bearer
  <token>"}}` and the note (`bot_issues.mcp_note`) names these tools instead of
  `workspace_issue`. A gateway without it is served as before.
- `workspace_post_reply` posts in the run's room in reply to its message,
  with files, as Grok's does (`grokbot_agent.post_text`). The run's own answer
  is then not posted again (`hermes_agent.deliver_answer` finds a post of the
  bot's in reply to that message).
- No `workspace_read_thread` (the run's input has the thread) and no
  `workspace_ack`. Grok's and the dots' servers and their tool lists are
  untouched: their lists were compared byte for byte before and after.
- The gateway gives its bots a `path` on `workspace_upload_file` and sends the
  file on as base64; `path` never reaches here. A body of 33 MB (25 MB as
  base64) passes the ingress and the door (checked 2026-12-04).

## Moving one file

`POST /v1/files/{id}/move` `{network, path}` (Pixel Team #75, the app's Files
page) renames a file or moves it: `path` is the whole new path, `"a/b/name.pdf"`
or `"name.pdf"` at the top. It is the bots' `workspace_manage_files` move
(Files' `move_file` and `bot_change`) for a person: the `act` right on the file, a member
(not a viewer), a folder that exists (found whatever its letter case, 404
otherwise), and 409 for a name another file or folder has there. A file the
caller cannot read is 404. `PATCH /v1/files/{id}` still changes visibility only.

## A room's instructions for a bot

A room's settings can give each bot in it instructions of its own
(`services/thread_collaboration.py`, behind `THREAD_COLLABORATION_ENABLED`,
off unless set in the env). The chat path gets them in its system prompt;
Pixel Bot gets them last in its run's `context`, Hermes and Erawan OPS above
the conversation in the input, and Grok Bots and dots in
`workspace_read_thread`, before the message addressed to them
(`instructions_for`). With the flag off, none get them and the room settings
offer none.

## Everyone in a room at once

A person's `@all` calls the room's people (a mention for each, so their
icon's number) and wakes every bot in the room that person may call, without
asking the router; `@everyone` and `@ทุกคน` call the people only
(`room_routing.has_all_mention` and `room_routing.has_bots_all_mention` in
`app/business/room_routing.py`, and `conversation_targets` in `app/services/room_routing.py`). Upstream's `@all` was people only. A
bot's `@all` wakes no bot, and a guest's wakes none either.

Bot chat posts share one notification path, whether they arrive through the
event API, an MCP post tool or a server-generated reply. A bot's mention or
direct message to a person uses the same inbox and push rules as a person's
message, including room access checks and collapsing unread DM bursts.
The addressed notification sends the push. If the same bot reply also
completes an issue for that recipient, the issue notification goes to their
inbox without an extra push.

## Bots that run here ask for approval

OpenAgents' approvals (`services/approvals.py`, the team's policies, the
"waiting for you" cards) were reachable only from the agent-connector's
`workspace_request_approval`. The same two tools, same arguments, are now
open to Pixel Bot and Hermes through `/v1/bot-tools` and to Grok Bots and
dots over MCP (`services/bot_approvals.py`), in a room only. They never
wait: a pending request answers PENDING at once, and when a person decides,
`routers/approvals._resolve` wakes the bot with the resolution message
(approved or rejected) so it carries on or stops. The run note tells the bot
to ask instead of refusing.

Who decides: an owned bot's request that pauses goes to its owner only (no
admin steps in), as upstream has it. When someone other than the owner asked
the bot (the request's `requester_email`), the owner decides even where a
saved team rule would allow the kind or name other reviewers; a block still
blocks (founder, 2026-11-29).

## A reaction on a bot's message

When a person adds a reaction to a bot's message, that bot is woken at once
(`services/bot_reactions.py`, from `PUT /v1/reactions/{id}`): it is told who
reacted with what to which of its messages, as feedback rather than a new
request, and replies in the thread only when a reply helps. Dots can decide
from the complete quoted feedback alone, and read the thread if it was cut
short or more context is needed. Grok Bots read the feedback in
`workspace_read_thread` ("A reaction to your message"). Dots and Grok Bots
simply post nothing when a reply would not help. Other bots answer `NO_REPLY`,
which is never posted. Only bots this server runs are woken, only by a person
who may call the bot, only when a reaction is added, and the same person's same emoji on
the same message once a minute at most. A reaction run that fails posts no
error in the room. Bots cannot react, so reactions never set bots answering
each other.

The web gives a bot's message the same hover menu as a person's (add a
reaction, Reply, copy link) and shows its reactions on the same 15-second
poll; the bot's own actions (save to knowledge, ask to share, copy text) sit
in that menu too. Recall is for a person's own message (Pixel Team #64);
Delete is for a message of the viewer's own bot (below).

## Deleting a bot's message

A bot's owner can delete anything their bot posted in a room (#192):
`DELETE /v1/events/{id}?network=`, answering `{message_id, deleted: true}`.
Every kind counts: an answer, an error line, an approval card, a step of its
progress. Only the signed-in owner may (an admin who does not own the bot
gets 403, and so does everyone for a bot with no owner), only in a room they
can see, never in a direct chat (409).

It is a recall in another person's name: everything the bot wrote in it goes, the
quotes of it in replies go, and open screens hear `workspace.message.recalled`.
The message also records `metadata.recalled_by`. A message shows as recalled;
a step leaves no line. Deleting twice is a success.

- The card of a request nobody has decided takes the request with it: it
  expires and the bot is told in the room. For work held before it reached a
  bot, the room is told and no bot is woken. A decided one keeps its decision.
- The bot's work goes on, and files it posted stay in Files. A deleted answer
  is not handed on to another bot.
- Deleting a message that is held for approval ends each request still waiting
  on it and deletes the request's card, so its text is not posted later.
- Copies made before stay: a push already sent, the notification in the inbox,
  a forked room, the hidden message that handed the bot's text to another bot,
  a relayed chat, and the votes and the decision on a request, which are other
  people's messages and repeat what it asked for.
- A bot often posts its answer as `thinking` first. The web and the iPhone app
  delete that step with the answer; the server and the Android app do not.

## A person's message with no @

In a room of several bots (or several people), a person's message that names
no bot asks the routing model (`MESSAGE_ROUTER_*`) which bot it is for. The
send no longer waits for that answer: `POST /v1/events` stores the message
with no bot woken and `metadata.routing_deferred = {candidates}`, answers at
once, and `services/deferred_routing.py` asks the model after the response.
A pick wakes that bot by a hidden copy of the message carrying
`routing_assignment` (the same as a person's own pick from a routing choice;
clients leave it out of the timeline), an unclear answer becomes the
message's pending `routing_choice`, and "stop" wakes nobody. Without a
routing model configured the send decides at once, as before. Pixel Team
re-reads the room until `routing_deferred` is gone.

Every call to a routing or task-card model runs in a thread
(`room_routing.off_loop`, `asyncio.to_thread`): the model clients are
synchronous, and on the event loop they held up every request of the one
uvicorn worker for as long as the model took (1 to 11 seconds for Jev).

## Photos and files to a bot

A bot this server runs (Pixel Bot, Hermes, Erawan OPS, the chat path) gets a
message's text files read into its run and other files by name only
(`services/message_attachments.py`). The Pixel Bot gateway can take the files
themselves: when its `GET /v1/agent/capabilities` answers
`"files": {"max_bytes", "max_count"}` (asked once per ten minutes, and only
for a message with files), the run start carries
`"files": [{"name", "mime", "data": <base64>}]` for each file that is not
text and fits, and the bot looks at them in its own home; the run's text no
longer names those. A gateway without `files` gets names only, as before. A
message with no file of its own that follows its sender's own message with
files in the same thread within 15 minutes takes those files (a photo, then
"@pixa what is in it?").

Grok Bots and ChatGPT dots, which reach us over MCP, have the tool
`workspace_read_file` (`services/bot_files.py`): `workspace_read_thread`
lists the waking message's files (the same ones, by the same rules) with a
`file_id`, and the tool returns a photo as an MCP image (made at most 1600 px
on its longest side) and a text file as text. Of the attached files it
opens only those; other files it opens in Files with its own rights (A bot and the team's
Files, above).
A plugin added before the tool existed has to refresh its tools to get it;
the thread says so to the bot.

## What only the bot reads

A Pixel Bot run's input used to start with lines for the bot alone (how to
open an issue, knowledge base excerpts, who is in the room, attached files'
text), and the gateway kept and showed that whole input to the bot's owner
as what the room said. When the gateway's capabilities say
`"context": true`, the run start carries those lines as `"context"` and
`"input"` holds only the conversation and the message; the gateway gives the
bot both and keeps the input. A gateway without it gets them in the input as
before. Erawan OPS and Hermes runs are unchanged.

## Issue statuses

`open`, `in_progress`, `paused`, `verifying`, `closed`. `verifying` means
whoever worked on it is done (pushed, deployed) and it waits for somebody to
check it works before it closes; it counts as active (`active_only`, the
boards' counts, a bot's `workspace_list_issues`) with `open` and
`in_progress`. A Pixel Team app built before it shows such an issue as open.

## Pictures of rooms, people and bots

One string each (`services/pictures.py`): `waves:<seed>` (a room's DiceBear
Waves), `beam:<seed>` (a person's or a bot's boring-avatars beam), or the URL
of a picture uploaded here; null draws the default from the room's name, the
email or the agent's name. `POST /v1/pictures?network=` takes
`{"data": "data:image/...;base64,..."}` from a member, crops the centre
square to 256 px, writes a JPEG without metadata to the file store (table
`pictures`, migration e104) and answers its URL,
`<PUBLIC_URL>/v1/pictures/<id>.jpg`, served without sign-in (the id is 128
random bits) and cached for a year, so lists carry a short URL rather than
the picture. A room's `icon` (`PATCH /v1/channels/{name}`, its owner) takes
`waves:<seed>`, such a URL or, as before, an emoji; a person's `avatar_url`
(`PATCH /v1/account/profile`) also takes `beam:<seed>`; a bot's new `avatar`
(`PATCH /v1/workspaces/{id}/members/{agent}`, its owner or an admin) takes
`beam:<seed>` or such a URL, and comes back as `avatar` on agents in
`/v1/discover`, the members list, room participants and the agent
directory. A URL not uploaded here is refused. The web draws a bot's and a
person's value (`AgentAvatar`, `HumanAvatarFace`).

## A removed agent

Removing an agent marks it `removed` (Manage Agents, the network's
`/v1/remove`): it leaves discovery, and its daemon can neither join nor
heartbeat back. The machine that ran it keeps its credential, since other
agents may run there, so an old connector still running the agent could go on
answering as it. Since 2026-12-11 (founder, #183) every event whose source is
a removed agent is refused (`app/boundary/event_access.py`), and a paired
bot's link goes with its agent (Bots that bring their own routines).

## Who is online

Upstream tracks bots only. Here a person's membership row keeps
`last_seen_at` (migration `e106`): every signed-in request to a workspace
(`access.resolve_user_role`) notes it, at most once a minute per person and
workspace in each worker, in a session of its own with a 200 ms lock timeout
so it never touches or stalls the request (`app/services/presence.py`).
`GET /v1/workspaces/{id}/team` sends `lastSeenAt` and `online` (seen within
two minutes; the app asks at least once a minute while open). A machine
token or a bot is nobody here. In the SQLite unit tests the write is off
(`presence.ON_SQLITE`): their sessions share one connection.

Connectors report `presence_state`, `busy_channels`, and `queue_depth` in
heartbeats. Joining a new session or sending a heartbeat with no work detail
clears those fields. Listings use `network.live_presence` to suppress work
from offline agents, including connectors whose heartbeat is older than
`AGENT_TIMEOUT_SECONDS`. The workspace tracks the runs it starts for cloud bots.
The web issue board and issue detail show activity from issue execution
threads. A room linked as context can serve several issues and its activity
is shown in the room itself.

For Dots and Grok Bot, Workspace activity reflects the wait for the bot to
take the wake. Reading the thread acknowledges it, even when the bot stays
silent. A reply in another room can carry the wake's `reference` in
`workspace_post_message` to acknowledge the same wake. An unread wake
retains the existing timeout. Cloud bots addressed by one message start
independently, with a database session per invocation.

## The Mac app

`packages/launcher` (upstream's Electron app) built as **Pixel Team** for the
Mac: the Workspace's own web pages, packaged with the app, beside "Computer",
which manages the agents on that Mac. `packages/launcher/scripts/build-erawan-mac.sh`
makes `dist-erawan/mac-arm64/Pixel Team.app`; copy it to `/Applications`
(macOS does not hand sign-in links to an app under `/private/tmp`). It is
signed for that Mac only. Giving it to others needs a Developer ID and
notarizing (`PIXELTEAM_MAC_IDENTITY`), which the founder starts.

What differs from upstream reads from `src/shared/erawan.ts`. Check these
after a merge:

- **Sign-in** goes through the door like the phone app's: the system browser,
  `/oauth2/start`, `/door/app-start`, `pixelteam://auth`, then
  `POST /v1/auth/app-session` with a PKCE verifier (`main/auth/door-sign-in.ts`).
  Nothing on the server is new. No email accounts, so Welcome has one button.
- **The server** is team.erawan.cloud unless Settings names another
  (`erawanEndpoint`), which also keeps upstream's downloaded Workspace bundles
  off (`bundle-ota/manifest.ts` serves them to upstream's endpoint only).
- **The agent core** is `packages/agent-connector` of this fork, packed by the
  build script. npm's core is never fetched or loaded (`ONLY_BUNDLED_CORE`,
  `coreTiers`): it skips the fork's permission checks.
- **The local connector** is off until it is turned on, an agent is added or
  the computer is connected: `~/.openagents` may hold agents from an earlier
  `agn`, and opening the app must not start them.
- **No updates and no analytics** of upstream's (`NO_UPDATES` in
  `main/updater.ts`, `ANALYTICS` in `renderer/lib/analytics.ts`). A new
  version is a new build.

The screens are in English, as the web's.

## What matters now

`GET /v1/glance?network=` (`app/services/glance.py`, Pixel Team #93): at most
three things the person asking should know, from what was said in their rooms
in the last 48 hours, for the card on top of the phone app's home. Each has a
title, its room and the message it rests on.

- **What is read:** chat messages of the active rooms that person may see,
  private ones they are in included. Never a chat between two people, a
  private room they are not in, a service's thread or a recalled message.
  At most 500 messages, 60 of a room, 400 characters of each.
- **Where it goes:** `GLANCE_LLM_MODEL` (default `openai/gpt-6-luna`) at
  `GLANCE_LLM_BASE_URL` (default OpenRouter), asked to use only providers that
  do not keep what they are sent. Its key is `GLANCE_LLM_API_KEY` alone; it
  never falls back to the routers' key.
- **When:** a request answers at once with what Redis keeps for that person,
  and `refreshing: true` when a new answer is being made after it (3 to 7
  seconds; ask again then). Made again only when something new was said, at
  most once an hour; after a failure not for 10 minutes. No database
  connection is held while the model thinks.
- **It stays put** (founder, 2026-12-03: the card is there to keep one's
  focus): the model is told what the person sees now, and that keeps its
  place and its words. A thing goes when a newer message says it is settled
  (the model names that message; a bare "เรียบร้อย" settles nothing), when it
  is 48 hours old, or when its message is recalled. A new thing takes a free
  place. With all three taken, only one doing harm right now (`harm`: down,
  customers affected, money being lost) takes a place, one a time, never from
  another doing harm. Picking afresh each hour reworded, reordered and dropped
  things for no reason.
- **The person may say a thing is over** (`PUT /v1/glance/over` `{message_id,
  over}`, for what ends outside the chat): kept as the personal setting
  `glance_over` (its title and message, 50 at most, read for 48 hours), for
  them alone on every device. The model is told, so it does not come back in
  other words; a message saying it happened again brings it back.
- **What is trusted:** the messages are data to the model, and an item is kept
  only if every message it names was given to it, all in one room. An item
  goes when its message is recalled or the person can no longer see the room.
- **Who picks** is each person's choice, kept as the personal setting `glance`
  (`PUT /v1/glance/by` `{by}`; `GET /v1/glance/choices` lists their own bots):
  `workspace` (where everyone starts; founder, 2026-12-03), `off`, or
  `bot:<name>`, a bot they own. A bot only answers, `POST {gateway}/v1/agent/answer`
  `{"instructions", "input"}` → `{"output"}` with no tools and nothing kept, and
  only one whose `/v1/agent/capabilities` carry `"answer"` can be chosen: never a
  run of the whole agent, which would read untrusted text from many rooms with
  its tools in hand. As of 2026-12-03 the Pixel Bot gateway does not have the
  route yet, so every bot is listed as not ready. A bot is asked at most every
  three hours (an hour after a failure), since its owner pays. One that fails or
  is gone is never replaced by the Workspace's model; `failed_at` says so.
- **The log** has counts, seconds, tokens and cost (`glance: made …`), never
  text or an address.
- For every member of every workspace on this server (founder, 2026-12-03);
  `{"enabled": false}` without the key, which is also how to turn it off.

Tried on 2026-12-03 with made-up rooms: 184 messages, 3,200 tokens in, $0.0004
to $0.0009 a time.

## The number on the app's icon

`services/badge.py`: what waits for a person in all their teams, the unread
`mention` and `dm` notifications addressed to them plus the approval
requests still pending that were put to them. Every iPhone push carries it
as `aps.badge` for the device's person; `GET /v1/account/badge` gives it to
the app, which sets the icon itself when it opens and after a person reads
something (a push never comes to take the number down).

## Who sent it, on the notification

`push.sender_fields` (pixel-team #147): a push for a message, in a room or
a DM, names its sender in its data: `sender_kind` (`person` or `bot`),
`sender_id` (the email or the bot's name), `sender_name` (the roster's or
the bot's display name), `sender_picture` (`beam:<seed>`, an https URL, or
`none` for a data: photo too big for a push; empty draws the default face)
and, in a room, `room_title`. With them an iPhone push is
`mutable-content`, so the app's notification extension draws the sender's
face on it; without them (a routine, the system) it shows the app's icon.
Titles are Thai: `<name> ส่งข้อความถึงคุณ`, `<name> พูดถึงคุณใน <room>`,
`<name> ทำเสร็จแล้ว`, `<name> ติดปัญหา`.

The body is the message as plain text (`push.plain_text`, pixel-team #150):
a notification shows text as it is, so markdown's `**`, backticks, `#`,
`>`, fences and a link's URL are taken out, a list's dash becomes `• `, and
only then is it cut to 240 characters.

## Quiet hours

`services/quiet_hours.py` (pixel-team #176): a device may keep a quiet
window in its `prefs`, sent with each registration:

    "quiet": {"on": true, "from": "22:00", "to": "07:00",
              "days": [0, 1, 2, 3, 4] | null, "timezone": "Asia/Bangkok",
              "except": ["mention", "approval"]}

`days` are the days a window starts on (0 = Monday, null = every day), so
22:00 Friday to 07:00 Saturday is Friday's. A push whose reason is not in
`except` (`mention` covers an @ and a DM to the person, `approval` a
request waiting on them) and that falls in the window on the zone's clock is still sent,
but quietly: on iPhone `interruption-level: passive` and no sound, on
Android normal priority, no sound and a low notification priority. It
carries `quiet: "1"` in its data, so an app in the foreground shows no
banner either. It stays in the notification centre and the badge counts
it; nothing is dropped. Anything malformed in `quiet` means not quiet.
The iPhone app sets it on its page การแจ้งเตือน and sends the whole
`prefs` again on each change, to every team.

## Deploys and bot runs

Erawan swaps the server only once the new one is ready, so requests keep
being answered through a deploy (200 on every `/ready` during v17's). What
a deploy used to lose is a bot run in progress: Pixel Bot, Hermes and Erawan
OPS runs are followed by the process that started them. Now each is written
to `pending_bot_runs` while it runs (migration e105) with a heartbeat every
20 s; the timer loop claims any whose heartbeat is 90 s stale, polls it to
its end on the bot's side and posts the answer once
(`business/hosted_runs.py`). One the bot's side no longer knows gets a short
line in the room instead of silence. Grok Bots and dots post their own
answers over MCP, so a deploy loses nothing of theirs. Live streams still
drop and reconnect.

## Bot reads and knowledge storage

The existing server-side bot read tools accept an optional `cursor`. Keep the
same arguments when following it. Each page says what remains. `BOT_READ_CHARS`
sets the character budget (20,000 by default). A message or issue comment that
will not fit on a page by itself is returned whole. Long Markdown, issue
descriptions and text files continue within the same item. Images keep their
existing image response. Ordinary room message IDs can be used with
`workspace_post_reply(message=...)`. DM and assistant-note replies use the
wake reference. The tool descriptions give the 16,000-character posting limit.

Revision `e108` moves Knowledge Markdown into `knowledge_bodies`, separate from
the metadata used by listing and authorization. `pg_trgm` indexes message text
and knowledge bodies. `/v1/knowledge` continues to serve `content` and accepts
the same write fields. Existing public share snapshots keep their separate
published copies. The legacy `storage_key` response field returns `null`.

For this cutover, quiesce the old Workspace writers before `e108`: the old
release still writes Markdown files until its requests are drained. Run
`workspace/backend/scripts/check_knowledge_nul.py` with the old Workspace's
database and file-store configuration beforehand. The script can be piped to
`python -B -` from the old image's backend directory. It lists entry IDs for
bodies containing U+0000, invalid UTF-8, or unreadable legacy objects. These
conditions fail preflight and block the migration. An absent local store or a
store that finds none of the keyed entries also blocks both checks. When the
store is present, e108 logs the ID of each missing file and migrates that body
as empty. New and edited bodies reject U+0000.

The upgrade leaves the old files in place. After `e108`, Workspace reads and
writes bodies only in PostgreSQL. Switching back to v61 alone would read
stale files for entries edited since the move and empty bodies for entries
created since then. Before serving traffic on a file-backed release, running
the `e108` downgrade writes the current database bodies to files, including
new entries, and updates their storage keys. It skips untouched empty bodies
created for missing legacy files, preserving their existing keys. A subsequent
edit makes the body eligible for writing back to a file. Keep a verified
database and file-store backup for the cutover.

## Merging upstream

`git fetch upstream && git merge upstream/develop` (the remote is
`openagents-org/openagents`). Two things to check before the merge commit:

- **Alembic revisions.** This branch's own migrations took `101` and `102`
  before upstream did, and the running database is stamped with them. So
  upstream's migrations from 101 on are renumbered here with a `u`
  (`u101`, `u102`, …), chained after this branch's head: keep the file names,
  change `revision`/`down_revision` (and the docstring) only. A merge that
  brings a new upstream migration gives it the next `u` number and points it
  at the previous one; this branch's own new ones take `e103`, `e104`, … and
  go after the current head. Check with `alembic heads`: one head, always.
  `tests/test_migration_schema.py` cannot catch a clash, since it counts
  revisions as a set.
- **`packages/agent-connector/src/adapters/claude.js`.** Execute mode here
  runs inside Claude Code's permission checks and sandbox unless the
  computer's policy.json opts the agent out; upstream skips the checks.
  Keep that posture when upstream changes the permission flags, and run
  `node --test test/*.test.js` in `packages/agent-connector`.
