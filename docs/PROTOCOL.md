# Backend protocol (Live Chat AI)

What `im_livechat_ai` 18.0.2.4.4 sends to an AI backend and what it accepts back. It implements
[contract v1.6](CONTRACT.md) (sections 3.3 to 3.9, 3.14 and 3.15), the same wire format as Discuss AI and Project AI, with
the Live Chat values of section 3.1: session id prefix `woow-ai`, `surface.type` `livechat`, whole (not
streamed) LiteLLM replies, text-only replies, clickable links only to the site's own hosts, and no
identity block in the system message.

## Where the settings live

| Layer | Who | Menu | Settings |
|---|---|---|---|
| **AI connection** (`im_livechat.ai.connection`, 「AI 連線」) | system administrators | Live Chat > Configuration > AI Connections | backend (LiteLLM, n8n or woowtechbot / MausBot), endpoint URL, API key or signing secret, model, timeout, retries, how documents are sent, request content logging, safe for customers, readiness |
| **AI assistant** (`im_livechat.ai.assistant`, 「AI 助理」) | system administrators | Live Chat > Configuration > AI Assistants | name and avatar (its bot partner), its AI connection, system prompt, history messages, error message, 「可用在 Live Chat」 |
| **Live Chat channel**, tab 「AI 助理」 | Live Chat managers | Live Chat > Configuration > Channels | Answer With AI, which AI assistant (only those ticked 「可用在 Live Chat」), welcome message, handoff message, waiting notice, pause and wait minutes, optional handoff keywords |

Several assistants may share one connection, and several channels one assistant. Live Chat managers
never see a URL or a key: the channel shows the assistant's description, its state and, when its
connection is not marked 「可給客戶使用」, a warning.

## Limits and queue caps

**Rate limits live in the LiteLLM key.** Give every Live Chat assistant's connection its own LiteLLM
virtual key, restricted to its model, with requests and tokens per minute, parallel requests and a
budget. A woowtechbot / MausBot server has [limits of its own](#limits-of-the-bots-server). Odoo has no usage limit: the monthly usage (Live Chat > Configuration > AI Usage) is a reference
for invoicing by hand.

Odoo only has technical queue caps:

| Cap | Value |
|---|---|
| Replies at a time per conversation | one (an advisory lock per conversation); a newer visitor message supersedes the pending reply, which then answers all of them. A handoff the visitor asks for by keyword runs beside a reply that is still being written (one handoff at a time, a second advisory lock; contract 3.5 item 4): the backend's late answer is dropped during the wait or after an operator's reply, and posted while nobody is online. When that answer asks for a human too, the handoff message and the notification are not repeated during the wait or, while nobody is online, within the wait minutes; after that, or when an operator came online in between, it counts as a new request |
| Unfinished replies per Live Chat channel | 30; system parameter `im_livechat_ai.max_active_jobs` (0 turns the cap off) |
| Unfinished replies of the whole database | 60; system parameter `im_livechat_ai.max_active_jobs_total` (0 turns the cap off): an abuse bound, whatever the processes |
| Reply threads holding a connection, per Odoo process | half of what the process's connection pool (`db_maxconn`) leaves after the cron threads, at least 1; the other half stays free for web requests. One slot is only for handoffs and notices: an extra one while all of them stay within half of the pool (`workers` > 0), else one of these; the replies of one AI connection leave one reply slot to the others when there are three or more; a single slot is shared. A reply thread takes a slot before it opens its database cursor and waits for one holding no connection; after 5 minutes (1 minute for the recovery cron's threads) it gives up and the job stays pending for the recovery cron |
| A message a cap refuses | no reply job; the conversation gets the blocked notice once per period, the operators one alert per period and at most one per channel in 10 minutes (its own alert: it does not hide the blocked alert), the server log a warning at most every 10 minutes |
| Debounce | 1.5 s: rapid visitor messages get one reply |
| Runs of one reply job | at most 3 (a run is restarted only after a crash or a restart: the recovery cron takes a running job over when its lock is free, 10 s after it started) |
| Age | a reply job older than 30 minutes is given up; the operators are alerted |
| Failure alerts | the visitor gets the error message every time; the operators get at most one alert per kind of failure (HTTP 429, HTTP 500, a timeout, an aged-out job ...) and channel in 10 minutes, counted from that alert (jobs that fail together in several threads claim it one after the other) |

## Common context

A woowtechbot / MausBot bot gets less of this: no system prompt, no current time and no visitor identity (see
[its section](#woowtechbot--mausbot-backend-bot_api)).

- **Session id**: `woow-ai-<first 8 hex of database.uuid>-<discuss.channel id>`, stable for one
  conversation (the same rule as Discuss AI: a `discuss.channel` id never repeats in one database).
- **History**: the last *History Messages* (1-200, default 50) messages of the conversation, oldest
  first. Visitor messages are `user` turns. Operator messages are `user` turns starting with
  `[真人客服 <name>] `, so the model reads them as a colleague's words. AI replies are `assistant` turns.
  Notification messages (the blocked notice, rating notices) and internal notes are never part of it.
- **Events**: facts the model must know, `{time, kind, text}`: `operator` (operators wrote in the
  conversation), `offline_handoff` (since 18.0.2.4.4: the visitor asked for a human while no operator was online;
  the operators were notified, so contact details the visitor writes here reach them; sent until an operator
  writes, while that notice is in the history sent) and `resume` (a handoff wait ended and no operator answered).
- **System prompt**: the AI assistant's prompt. Odoo adds no persona.
- **Current time** (contract 3.6, 3.7): every LiteLLM and n8n request carries the time it was built at, so the model never guesses
  the date (the staging bench had a model tell a customer on a Saturday that it was Wednesday). n8n gets `now`,
  LiteLLM one line that ends the system message. The time zone is the first one set of: the company's (the time
  zone of its working schedule where the Resource module is installed, else the time zone of its contact), the
  visitor's (a guest's time zone, else the user's), `UTC`. A name that is not a known IANA time zone counts as
  none. The company is the one the reply job runs with: the database's main company (jobs run as the superuser).
- **Names** (contract 3.14): Live Chat sends a person's text as typed (no speaker label). A name with an `@` (a
  partner named after an email address) counts as no name; a name inside text the model reads (the operator's
  name in `[真人客服 <name>] `, the metadata) follows the one-line rule: one line, brackets as parentheses, at
  most 80 characters.
- **Visitor identity** (n8n only): `user` with `user_id`, `partner_id`, `guest_id`, `name`, `email`, `lang`,
  `tz`, `is_portal`, `is_guest`, `company_id` and `visitor_key` (`guest:<id>`, `partner:<id>`, or `public`
  for the website's public user). Never the IP address, visited pages or tracking data. LiteLLM never
  receives the email, and its system message has no identity block: visitors are mostly anonymous.

## Timeouts and retries

- The connection's **Timeout (seconds)** is the time for one answer, retries included: 10 to 300 s; new
  connections get 45 s (LiteLLM) or 120 s (n8n, woowtechbot / MausBot). Each call waits at most the time left for the backend (the
  wait between received bytes), after at most 10 s to connect, so a backend that keeps sending bytes slowly can
  take longer.
- A call is retried (at most the connection's **Retries**, 0 to 2, default 1) only when the request was not
  sent (connection refused, unknown host, connect timeout) or the backend answered HTTP 429 or 503 (a
  woowtechbot / MausBot bot also HTTP 409 without a `status`: it is at its limit; a poll of its answer is never a reason to send
  the message again). The
  waits are 3 s, then 10 s, and a retry never starts when its wait would reach the deadline. After the wait the
  gate is checked again (below): when the AI was turned off or can no longer answer, the retry is not sent.
- Never retried: a read timeout, a reset after the request was sent, any other answer (401, 502 and 504
  included). Redirects are never followed: enter the final URL.
- A long n8n workflow should use an in-cluster URL (`http://<service>.<namespace>.svc.cluster.local`), or
  answer `{"skip": true}` at once. Cloudflare cuts a request after about 100 s.

## LiteLLM backend (`openai`)

```http
POST {endpoint}/chat/completions
Authorization: Bearer <API key>
Content-Type: application/json
```

The body is compact UTF-8 JSON:

```json
{
  "model": "chatgpt-pool/gpt-6-sol",
  "messages": [
    {"role": "system", "content": "<the assistant's prompt, the event notes, the handoff line, the time line>"},
    {"role": "user", "content": "請問營業時間？"}
  ],
  "user": "woow-ai-0edfec80-42",
  "metadata": {"session_id": "woow-ai-0edfec80-42", "surface_type": "livechat",
               "surface_livechat_channel_id": "3", "odoo_guest_id": "7", "odoo_name": "訪客",
               "odoo_lang": "zh_TW", "odoo_is_portal": "false", "odoo_is_guest": "true",
               "livechat_channel": "官網客服"}
}
```

- `model` is required: a LiteLLM connection without a model is not ready. Never `tools`, `tool_choice`,
  `temperature`, `max_tokens` or `stream`: those are set on the LiteLLM side.
- `messages`: one system message first (never empty since 18.0.2.1.0: it always has the time line), then turns
  that start and end with a
  `user` turn (the welcome message before the first visitor message is dropped; AI replies after the last
  visitor message are moved before it).
- The system message is the assistant's prompt, the event notes, the handoff line when the channel has operators
  (the model ends its reply with a line `[[handoff]]` to hand the visitor to a human; the marker is removed before
  posting), then always the current time as one line, for example
  `Current time: 2026-11-28 10:20 (Saturday), time zone Asia/Taipei (UTC+08:00).` Live Chat has no identity block,
  and the time is not in the metadata.
- `metadata`: string keys and values, at most 16 keys of at most 512 characters: `session_id`, the surface
  as `surface_<key>`, the visitor as `odoo_<key>` (never the email), then `livechat_channel`.
- **Answer**: `choices[0].message.content`, a string or its `text` and `output_text` parts (joined with a
  line break). `<think>` blocks and special tokens such as `<|im_end|>` are removed until nothing changes (a
  removed block can join the halves of a token; nested tokens such as `<|<|x|>x|>` go too), then every speaker
  label at the start and every template line at the end (see [Labels in answers](#labels-in-answers)). An empty answer
  is `invalid_response`.
- **Usage**: `usage.prompt_tokens`, `completion_tokens` and `total_tokens` (the `input_tokens` and
  `output_tokens` aliases are accepted; the total is their sum when it is missing).

### Visitor files

Live Chat visitors stay text-only: the module does not enable file upload in the chat widget (owner
decision 41). The rules below apply to files that do reach a conversation, for example from portal users or
employees chatting as visitors. Attachments of AI, OdooBot and operator messages are never sent. Odoo
extracts no text and converts nothing.

| What | How it is sent to LiteLLM |
|---|---|
| Images (png, jpeg, gif, webp; the type is detected from the content) | an `image_url` data URI: only the 3 most recent visitor messages, at most 4 images, 5 MB each |
| Documents (PDF, docx, xlsx, xls, csv, txt, md, json) when the connection's *Documents Users Send* is 「把檔案送給模型」 | a `{"type": "file", "file": {"filename", "file_data"}}` part with the original bytes and mimetype, plus a line `[附件] <name>（<mimetype>，<size>）：檔案已附在這則訊息`: only the 5 most recent visitor messages, at most 5 documents, 4 MB each |
| Documents in 「只給下載連結」 mode, older or larger files, other types | a line `[附件] <name>（<mimetype>，<size>）：<signed url>`; a file left out because of a limit adds a `[附件說明]` note |
| Active or dangerous types (html, svg, xml, javascript, executables, zip archives with executables, archives Odoo cannot look into) | always a link, never inlined |

Images and documents share **7 MiB** of data-URI characters per request (about 5.25 MiB of file bytes).
With *Log Request Content* on, the base64 of every data URI is stored as `<N bytes base64 omitted>`.

### When the model cannot read a file

A model, or the route LiteLLM picks for it, may refuse a file type, and the files of the last visitor messages go
with every request: without a fallback one such file made every later turn fail (the staging bench: a PDF refused
with HTTP 500, a `.txt` with 400 and 422). So, contract 3.7:

- A request with file parts (inline images, or documents as `file` parts) that the backend answers with HTTP 400,
  413, 415, 422 or 500 is sent again **at once**: first without the file parts of the earlier visitor messages,
  then, when that is refused the same way and the newest visitor message still has a file part, without any file
  part. A request without file parts, and any other answer (401, 404, 502, 429 after its retries, ...), is handled
  as before.
- A file left out is its line `[附件] <name>（<mimetype>，<size>）：<signed url>`, followed by
  `[附件說明] <name>：模型無法讀取這個檔案，只附下載連結。`
- These requests are not retries: no wait, and the connection's *Retries* does not count them. Each request, the
  first one and each fallback request, has its own *Retries* for HTTP 429 and 503 (the waits start again at 3 s).
  The connection's timeout bounds them all: none is started with less than one second left before the deadline of
  the answer (checked again right before it is sent), and its connect and read timeouts are at most the time
  left.
- Each request writes its own call log (a refused one `http_error` with its HTTP status). The answer is the first
  one that succeeds; when none does, the visitor gets the error message, as before.
- **The conversation remembers**: when a fallback request is answered, the reply job keeps the ids of the files it
  left out (*Files Sent as Links Only*, `im_livechat.ai.job.file_fallback_ids`), committed right after that
  answer, before the reply is posted. Every later request of the conversation, a later run of the same job
  included, reads the files its jobs keep and, where such a file would be a file part, sends its line and the note
  instead; they take nothing of the counts or of the 7 MiB. When no request of the turn is answered (the backend
  may be down for every request), nothing is remembered. The memory lasts as long as the conversation (those jobs
  are not deleted by the 30-day cleanup); a new connection or model does not clear it. A system administrator
  clears it with *Forget Files Sent as Links* on one of the conversation's reply jobs (Live Chat > Configuration >
  Reply Jobs, filter *Files Sent as Links Only*): the whole conversation forgets them.
- Before each fallback request the run-time gate is checked again, as before a retry (the AI may have been turned
  off, or the connection or the assistant changed, while the previous request ran): when it blocks, no request is
  sent and the job is skipped (with the blocked notice when the AI cannot answer). Each fallback request is built
  again, its current time too, with the same choice of files minus the ones it leaves out.
- n8n is not concerned: it always gets signed links (`attachments`).

## n8n backend (`n8n`)

```http
POST {endpoint}
Content-Type: application/json
X-Woow-Timestamp: 1793430000
X-Woow-Signature: sha256=<hex HMAC-SHA256(secret, "<X-Woow-Timestamp>.<raw body>")>
```

There is never an `Authorization` header. The two signature headers are sent only when the connection
has a signing secret (its *Signing Secret*, stored like an API key and never sent). The body is compact
UTF-8 JSON, and those exact bytes are signed and sent:

```json
{
  "event": "message",
  "session_id": "woow-ai-0edfec80-42",
  "action": "sendMessage",
  "sessionId": "woow-ai-0edfec80-42",
  "chatInput": "請問營業時間？",
  "assistant": {"id": 5, "name": "官網助理"},
  "contact": {"id": 3, "name": "官網客服"},
  "user": {"user_id": null, "partner_id": null, "guest_id": 7, "name": "訪客", "email": "", "lang": "zh_TW",
           "tz": "Asia/Taipei", "is_portal": false, "is_guest": true, "company_id": null,
           "visitor_key": "guest:7"},
  "channel": {"id": 42, "type": "livechat",
              "livechat": {"livechat_channel_id": 3, "livechat_channel_name": "官網客服", "channel_id": 3,
                           "channel_name": "官網客服", "operator_name": "客服小明", "country_code": "TW",
                           "visitor_kind": "guest", "handoff_available": true}},
  "surface": {"type": "livechat", "livechat_channel_id": 3},
  "system_prompt": "你是官網的客服助理。",
  "message": {"id": 991, "text": "請問營業時間？", "attachments": []},
  "history": [{"role": "assistant", "text": "您好，有什麼可以幫您？", "attachments": []}],
  "events": [],
  "now": {"utc": "2026-11-28T02:20:33Z", "local": "2026-11-28T10:20:33+08:00", "tz": "Asia/Taipei",
          "weekday": "Saturday"}
}
```

- `assistant` is the AI assistant that answers: new workflows read it. `contact` is the Live Chat channel,
  kept for the workflows written for 18.0.1.x.
- `channel` is the conversation (`discuss.channel`); `channel.livechat` describes the Live Chat channel,
  its operator and the visitor kind (`guest`, `partner`, `public`, `employee` or `portal`).
  `handoff_available` is true when the channel has operators.
- `action`, `sessionId` and `chatInput` are the fields an n8n **Chat Trigger** reads (the same values as
  `session_id` and `message.text`).
- `message` is the visitor message being answered; `history` the rest of the context; `events` is always
  present (`[]` when there are none).
- `now` is the current time when the request is built: `utc` (`YYYY-MM-DDTHH:MM:SSZ`), `local` (the same instant
  in `tz`, with its offset), `tz` (an IANA name: the company's time zone, its working schedule's or its contact's,
  else the visitor's, else `UTC`) and
  `weekday` (the English name of the day of `local`). `user.tz` stays the visitor's own.
- `attachments` list the files of visitor messages as `{"id", "name", "mimetype", "size", "url",
  "expires_at"}`; nothing is inlined, the workflow downloads what it needs. AI and operator entries always
  have `[]`.
- Visitors are mostly anonymous: give the model public, read-only tools only, and tick 「可給客戶使用」 on
  the connection only after checking that the workflow looks up no company data, calls no tools and keeps
  no memory across conversations.

### Verifying the signature (required when a secret is set)

Verify the **raw bytes** (enable *Raw Body* on the Webhook node), refuse a timestamp more than 300 s away
and compare in constant time. Code node (needs `NODE_FUNCTION_ALLOW_BUILTIN=crypto`; keep the secret in an
environment variable, never in the workflow):

```js
const crypto = require('crypto');
const SECRET = $env.WOOW_AI_SIGNING_SECRET;
const item = $input.first();
const raw = (await this.helpers.getBinaryDataBuffer(0, 'data')).toString('utf8');
const h = Object.fromEntries(Object.entries(item.json.headers || {}).map(([k, v]) => [k.toLowerCase(), v]));
const ts = String(h['x-woow-timestamp'] || '');
if (!/^\d+$/.test(ts) || Math.abs(Date.now() / 1000 - Number(ts)) > 300) throw new Error('stale');
const expected = 'sha256=' + crypto.createHmac('sha256', SECRET).update(ts + '.' + raw).digest('hex');
const a = Buffer.from(expected), b = Buffer.from(String(h['x-woow-signature'] || ''));
if (a.length !== b.length || !crypto.timingSafeEqual(a, b)) throw new Error('bad signature');
return [{ json: JSON.parse(raw) }];
```

### Response

HTTP 200 with JSON, within the connection's timeout:

```json
{"reply": {"text": "markdown 文字"}}
{"reply": "text"}
{"replies": [{"text": "第一則"}, "第二則"]}
{"skip": true}
{"output": "markdown 文字"}
{"output": "好的，我幫您轉接真人客服，請稍候。", "handoff": true, "handoff_reason": "訪客要求專人"}
```

- `reply` posts one message, `replies` several (at most 10 are used), `output` (the answer of an n8n AI
  Agent or Chat Trigger) one, `skip` none: the job ends without a message. An n8n item list
  (`[{"output": ...}]`) is accepted: its first item is used.
- **Handoff**: `"handoff": true` (the JSON boolean, top level or in the first item) hands the visitor to a
  human: the reply text is posted first (`{"handoff": true}` alone posts the channel's handoff message),
  then Odoo pauses the AI, notifies the operators and waits for one. With `handoff`, `skip` is ignored.
  `handoff_reason` is optional: white space is collapsed and at most 300 characters are kept, shown to the
  operators and stored on the job. A Chat Trigger workflow, which can only answer `output`, ends it with a
  line `[[handoff]]` instead.
- `<think>` blocks and special tokens are removed until nothing changes, then every speaker label at the start of
  a reply text and every template line at its end (see [Labels in answers](#labels-in-answers)). Replies are text only: reply attachments are
  ignored.
- Anything else is `invalid_response`: a non-JSON body, another shape, `replies` that is not a non-empty
  list, a reply that is not text, an empty reply without `handoff` or `skip`. A non-200 answer is an
  `http_error`. When the agent fails, answer non-200 (for example 502). The visitor then gets the
  assistant's error message and the operators are alerted.

### n8n Chat Trigger (hosted chat) workflows

A workflow that starts with a **Chat Trigger** node (public chat) can be used as it is:

- **Endpoint URL**: `<n8n>/webhook/<webhookId>/chat`. **Signing Secret** empty: a public Chat Trigger checks
  no signature.
- The Chat Trigger answers `{"output": "..."}`, posted as one message. Such agents may take 20 to 30 s per
  answer: keep the n8n default timeout (120 s).
- Limits: the workflow keeps **its own memory per `sessionId`** and ignores `history` and `events`, so it
  does not see what an operator wrote during a handoff, and it cannot verify that the request comes from
  Odoo. For new workflows prefer a **Webhook** node with the signature check.

### Minimal n8n workflow

1. **Webhook**: method `POST`, path e.g. `livechat-ai`, *Raw Body* on, respond with a *Respond to Webhook*
   node.
2. **Code**: the signature check above.
3. **IF**: `{{ $json.event }}` equals `message`; the false branch answers `{"skip": true}` (the ping of Test
   Connection).
4. **AI Agent**: prompt `{{ $json.message.text }}`; system message from `{{ $json.system_prompt }}` and
   `{{ $json.events }}`; optional memory keyed by `{{ $json.session_id }}`; public, read-only tools only.
5. **Respond to Webhook**: JSON `{{ JSON.stringify({ reply: { text: $json.output } }) }}`.

n8n keeps the webhook body (the conversation) with each execution: set an execution retention, or do not
save successful executions.

## woowtechbot / MausBot backend (`bot_api`)

One bot of a woowtechbot or MausBot server (OpenMausBot's "Bot API"; contract 3.15). The bot keeps each
conversation in a thread of its own and answers from its own instructions, memory and model.

```http
POST {endpoint}
Content-Type: application/json
Authorization: Bearer <bak_… key>
```

`{endpoint}` is the address the bot's settings show: `…/hooks/api/bots/<bot id>/messages`. The body is compact UTF-8
JSON:

```json
{"message": "請問營業時間？", "thread": "<thread id>", "wait": 50}
```

- `message`: the text below. `thread`: the conversation's thread, left out when it has none.
- `wait`: the seconds the bot may hold the request before it answers "working": the whole seconds left before the
  deadline of the answer minus 1, at least 1 and at most 50. The POST is read for `wait` plus 10 s at most, and never
  past the deadline.
- Never sent: the assistant's system prompt (the bot's server hands every text it receives to its model as data from
  outside, not as an instruction), the handoff line, the current time (the bot adds its own), the visitor's email,
  the content or the download link of a file, OdooBot's messages in the session (notices for operators, such as a
  LINE delivery failure). A link somebody typed stays in their text. The connection's model and *Documents Users Send* are not used.

### The thread

Four fields of the session (`discuss.channel`; system administrators only, shown in no view) say which thread the conversation has:

| Field | Value |
|---|---|
| `ai_bot_thread` | the thread id the bot answered with |
| `ai_bot_thread_key` | `<connection id>:<first 16 hex digits of the SHA-256 of the endpoint URL>`: what the thread belongs to |
| `ai_bot_thread_message_id` | every message up to this id was given to the bot in a turn whose answer was posted |
| `ai_bot_thread_reply_ids` | the messages, newer than that id, the bot's answers were posted as (ids separated by commas) |

- With another connection or another endpoint URL the next message starts a new thread. A new key for the same
  address keeps the thread.
- When the bot has accepted a message, the thread and its key are stored. In a thread the session did not have
  before, `ai_bot_thread_message_id` becomes 0 and `ai_bot_thread_reply_ids` is emptied; in the thread it had, they
  stay as they are. This is written when the exchange ends, also when the turn failed (a timeout while the bot
  works), and committed before the answer is posted.
- Only a posted answer moves `ai_bot_thread_message_id`: it becomes the message that was answered (unless it is
  already greater), and the posted message joins `ai_bot_thread_reply_ids` (ids up to `ai_bot_thread_message_id` are
  dropped from it). A handoff the bot asked for without any text counts as an answer too. The bot is never sent one
  of its own answers back.
- So a message stays "to be given" until an answer that had it is posted. When an answer is never posted (a newer
  message superseded the turn, an operator took over, the AI was turned off or blocked, the turn failed or timed out
  while the bot worked), that question, and the earlier messages that went with it, are given to the bot again as
  earlier messages of the next turn, as long as they are still among the **History Messages** and fit the 20,000
  characters. Also after two such turns in a row.
- Only the module sets these fields: a value a caller gives when creating a session is emptied.
- They are emptied when the bot no longer knows the thread or its model asked its owner a question (below), and by
  `neutralize.sql`.

### The message text

These parts, separated by one empty line:

1. New thread only: `[Odoo 對話 <session id>]`.
2. The texts of the [events](#common-context), when there are any, between `[對話背景]` and `[/對話背景]`: all of them in a
   new thread; in a known thread only the ones that are new in this turn (the operator note when an operator's message
   is among the earlier messages sent now, the note of a request for a human while nobody was online until an
   answer to a message after the notice was posted, the note of a handoff wait that ended).
3. The earlier messages, oldest first, between `[對話紀錄]` and `[/對話紀錄]`: in a new thread
   all of the history before the message being answered, in a known thread the messages newer than
   `ai_bot_thread_message_id`, without the bot's own last answer. A visitor's message starts with `使用者：`, an AI
   reply with `助理：`, an operator's with its `[真人客服 <name>] ` label only.
4. The message being answered.

A visitor's file is one more line of its message: `[附件] <name>（<mimetype>，<size>）`. When the message being answered
has files, it ends with `[附件說明] 這個後端只收文字，檔案內容沒有送出。`.

A text somebody wrote never opens or closes a block: in it the four block lines and the start of the first line
(`[Odoo 對話 `) are sent with full-width brackets (`［對話紀錄］`). The empty lines of an earlier message are removed, and a
file name is on one line.

**A new thread**, in a conversation where an operator already wrote (`message`):

```text
[Odoo 對話 woow-ai-0edfec80-42]

[對話背景]
對話中以「[真人客服 姓名]」開頭的訊息是真人客服同事對訪客說的話，不是訪客說的，也不是你說的；不要推翻、否認或更改同事的說法與承諾，必要時請訪客等候同事處理。
[/對話背景]

[對話紀錄]
使用者：我上週訂的貨還沒到
[附件] 訂單.pdf（application/pdf，12.3 KB）

[真人客服 客服小明] 我幫您查一下
[/對話紀錄]

那現在呢？
```

**A known thread**: the bot answered, the operator wrote again, then the visitor asked the next question:

```text
[對話背景]
對話中以「[真人客服 姓名]」開頭的訊息是真人客服同事對訪客說的話，不是訪客說的，也不是你說的；不要推翻、否認或更改同事的說法與承諾，必要時請訪客等候同事處理。
[/對話背景]

[對話紀錄]
[真人客服 客服小明] 週六也有開
[/對話紀錄]

所以週六可以去？
```

**A known thread, a question whose answer was not posted** (the visitor wrote again while the bot answered):

```text
[對話紀錄]
使用者：請問營業時間？
[/對話紀錄]

有停車場嗎？
```

With nothing new but the message being answered, `message` is that text alone: `有停車場嗎？`.

A message is at most 20,000 UTF-16 code units. In a longer one the oldest earlier messages are left out first, then the
`[對話背景]` block; then the end of the message being answered is cut and closed with `…`.

### Answers

| The bot's server answers | What Odoo does |
|---|---|
| HTTP 200 `{"reply": "<text>", "thread": "<id>"}` | posts the text, cleaned like a LiteLLM answer (`<think>` blocks, special tokens, [labels and template lines](#labels-in-answers)). There is no `skip`, no handoff key and no reply file. A `[[handoff]]` marker in the text works as in a LiteLLM answer, but Odoo does not ask the bot to write it |
| HTTP 202 `{"thread": "<id>", "status": "working"}` | the bot has the message and still writes: polls `GET {endpoint}?thread=<id>` with the key every 2 s until HTTP 200. A poll that cannot be sent or read is tried again at the next interval; at the deadline the turn is a `timeout`. Any other status of a poll is `http_error` and ends the turn (HTTP 404 also forgets the thread). The message is never posted again, not even for HTTP 429 or 503: the bot already has it |
| `"status": "needs_approval"` (HTTP 202, to the POST or a poll of its answer) | the bot's model asked its owner a question and that thread never answers again: `invalid_response`, the thread is forgotten and the next message starts a new one |
| HTTP 404 to a POST with a thread | the bot no longer knows the thread: the same turn is sent again at once as a new thread, once |
| HTTP 409 with `"status": "working"` to a POST with a thread | the answer of an earlier turn is still being written: polls until HTTP 200 (the late answer, which is never posted) or HTTP 502 (the earlier turn failed), then posts the message again, once. When a poll says `needs_approval` or HTTP 404, the thread is forgotten and the turn is sent at once as a new thread; this is how a thread stuck on a question to its owner is found. A second HTTP 409 `working` is `http_error`, not retried |
| HTTP 429, HTTP 503, HTTP 409 without a `status` (the bot is at its limit), to the POST | [retried](#timeouts-and-retries), else `http_error` |
| Any other status of the POST (400, 401, 403, 404 for a new thread, 502 ...) | `http_error`, not retried |
| Any other body, no `reply` string, or an empty text | `invalid_response`; when the answer is an HTTP 200 with a thread, the thread is stored all the same |

The POSTs and polls of one turn are one request: they share the timeout, *Retries* does not count them, and they write
one call log, with the last HTTP status received (202 for `needs_approval` and for a timeout while the bot worked). The
Bot API reports no tokens: 0 is recorded.

### Limits of the bot's server

OpenMausBot 0.1.169; Odoo does not enforce them, except the length:

- 10 messages a minute per key (polls are not counted), 20,000 characters a message, text only.
- A fixed number of turns at once for the whole server (5 on a woowtechbot service by default).
- Through the Bot API the bot's model gets none of the bot's tools, only one to ask its owner a question. A key marked
  "Acts as me" lifts that: never use one here.
- The conversations are stored in the bot: its owner reads every thread in the bot's app.

## Labels in answers

The history marks an operator's text with `[真人客服 <name>] ` (and Project AI labels people with `[客戶 <name>] ` or
`[負責同事 <name>] `). A model may start its own answer with such a label; posted as it is, the answer would look
written by that person (the staging bench: 「[真人客服 實測台｜你（管理員）] QA-SENSOR-02 的單價為 600 測試幣。」 after an
operator pause). Contract 3.14:

- Before a reply is posted, every label at its start is removed, with the white space after it, as long as one is
  there: `[<kind>]` or `[<kind> <text without ] or a line break>]`, where `<kind>` is 真人客服, 客戶 or 負責同事
  followed by `]` or a space (ASCII or U+3000). So `[客戶服務中心] …` is not a label. White space is what Python's
  `str.isspace()` counts (spaces, tabs, line breaks, U+3000, no-break spaces ...) plus the zero-width U+200B and
  U+FEFF; white space before the first label counts as the start.
- It applies to every reply text: the LiteLLM answer and the woowtechbot / MausBot `reply` (after `<think>` blocks
  and special tokens), and n8n `reply`, `replies` and `output`. A `[[handoff]]` marker is removed first, so a label after the marker is the start too.
- Nothing else changes: a label later in the text, a leading bracket that is not such a label
  (「[注意] 截止日改了」), or a label directly followed by `(` (the text of a Markdown link,
  `[真人客服](https://…)`), stays.
- A reply that held only labels is empty: `invalid_response` for LiteLLM and woowtechbot / MausBot, and for n8n a reply with no text (with
  `"handoff": true` the channel's handoff message is posted, as for an empty handoff answer).
- **Template lines at the end** (contract v1.4, 3.14; the staging bench: an answer ended with a line `[Response]`):
  while the last line that is not blank holds only `[<word>]` or `[/<word>]`, that line is removed with the white
  space before it. `<word>` is one of `answer`, `assistant`, `context`, `end`, `eos`, `human`, `input`, `inst`,
  `instruction`, `output`, `question`, `reply`, `response`, `system`, `user`, in any ASCII case (nothing else: no
  other letters, no full-width brackets, no spaces inside the brackets, nothing else on the line). A template line
  anywhere but at the end, or after other text on the same line, stays. It runs before and after the labels at the
  start, and again after a `[[handoff]]` marker is removed, so a template line before or after the marker goes. A
  reply that held only template lines or labels is empty (as above).

## Test Connection (system administrators)

The button exists on the AI connection, on the AI assistant and on the channel's 「AI 助理」 tab. It never
runs the AI and shows only the HTTP status and one fixed sentence, never the upstream answer.

- **LiteLLM**: `GET {endpoint}/models` with the Bearer key. A warning is shown when the model is not in the
  answer's `data[].id` list. A connection without a model is refused before any call.
- **n8n**: the ping `{"event": "ping", "connection": {id, name}, "action": "loadPreviousSession",
  "sessionId": "woow-ai-ping-…"}`, signed like a message. From an assistant it adds `"assistant": {id,
  name}`; from a channel also the legacy `"contact"` (the channel). Any HTTP 200 is a success: answer it
  with `{"skip": true}`. A Chat Trigger answers `loadPreviousSession` itself, without running the agent.
- **woowtechbot / MausBot**: `GET {endpoint}?thread=<a new UUID>` with the key. The bot's server answers HTTP 404 with
  a JSON object when the key is valid, the Bot API is on and the bot's AI can take Bot API calls: that is the success
  (「連線正常：金鑰有效，Bot API 已開啟。」). No model runs, no thread is made, and the call does not count in the key's
  limit. HTTP 401: the key is not valid. HTTP 403: the Bot API is off for this bot, or the AI the bot uses cannot
  take Bot API calls. A connection without a key, or with a URL that is not a Bot API address, is refused before any
  call.
- Connect timeout 10 s, read timeout 15 s, no redirects.

## Reply rendering

Every reply is treated as untrusted text: a small markdown subset (paragraphs, line breaks, bold, italics,
lists, tables, headings, code) is rendered after escaping, and the result is sanitized. Only `http(s)`
links to the site's own hosts (`web.base.url` and the websites' domains) become clickable; any other link,
a link with userinfo (`@`) or a backslash, and every other scheme stay plain text. Quotes and lists deeper
than 8 levels are rendered flat, so no reply can exhaust the recursion limit. A heading line longer than 2000
characters as written is shown as a paragraph; bold, italics and strike-through are skipped in a piece of a
line longer than 2000 characters counted after escaping (an `&` counts 5); code spans and links still work. A table has at most 30 columns (a wider one is shown as text) and
3000 cells (later rows are shown as text). Every step takes time linear in the reply.

## Signed download URLs

`GET {web.base.url}/im_livechat_ai/attachment/<id>/<expires>.<hex HMAC-SHA256(database.secret,
"im_livechat_ai|<id>|<checksum>|<expires>")>`, valid 1 hour. Only attachments of messages in a live chat
session are served, as a download (`Content-Disposition: attachment`, `X-Content-Type-Options: nosniff`,
`Cache-Control: private, no-store`); anything else is a 404. `web.base.url` must be the public address
of the site: the backend downloads from there.

## Call logs and usage (system administrators)

- One call log per answer (retries included), and one more for each request of the file fallback: status `ok`,
  `http_error`, `timeout`, `invalid_response` or `error`, the HTTP status, the duration, the tokens, the assistant,
  the connection, the conversation and the reply job. The error is the exception type name, never the upstream body or the key. Rows written
  by 18.0.1.x keep their statuses (`success`, `retry`).
- The request and response content is stored only while the connection's *Log Request Content* is on;
  turning it off erases what was stored. Call logs and finished reply jobs are deleted after 30 days, except the
  reply jobs that remember files the model could not read: that memory lasts as long as the conversation (see
  [When the model cannot read a file](#when-the-model-cannot-read-a-file)).
- **AI Usage**: one permanent row per assistant, connection, Live Chat channel and UTC month: replies,
  failed replies, prompt, completion and total tokens (n8n and woowtechbot / MausBot report no tokens: 0).

## When the AI cannot answer

When a channel's AI is on but its assistant is archived, not ticked 「可用在 Live Chat」, or its connection
is not ready (archived, no URL, a URL that is not allowed, no key or no model for LiteLLM, no key or not a
Bot API address for woowtechbot / MausBot):

- no reply job is created and no backend is called;
- the conversation gets one fixed notice per blocked period, posted as a notification (never part of the
  history, never answered);
- the channel's operators get one alert per blocked period (an OdooBot message and a toast), at most one per
  channel in 10 minutes; the alert is claimed with one update of the channel row, so concurrent requests and
  job threads never both alert (the row lock does not conflict with inserts that reference the channel). The
  alert that the caps refuse messages is a separate one with its own period and window. An alert that reached
  nobody (no operator found, every message failed) is not counted: the next message tries again;
- the server log gets a warning at most once every 10 minutes per channel and process.

The gate applies again when the reply job runs, before each retry and each fallback request, and before it posts
the answer (contract 3.5, 3.7): a job blocked then makes no call (no other call), or posts no answer, is `skipped`,
and the conversation gets the notice once per blocked period. A job whose channel's AI was turned off is skipped
quietly.

The blocked period ends when the AI answers again (a reply job is queued).

The notice is a notification: a session bridged to LINE does not forward it (the LINE bridge forwards comment
messages only), so a LINE visitor gets no notice; the operators still get the alert. The error message of a
failed reply is a comment and reaches LINE.

**Not in 18.0.2.0.0:** the "typing…" indicator while the backend works (contract 3.5 item 7): the AI
assistant's bot partner is not a member of the session, and Odoo 18 shows typing only for members. Planned for
18.0.2.0.1.
