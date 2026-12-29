# -*- coding: utf-8 -*-
"""The Bot API backend (contract 3.15): one bot of a woowtechbot or MausBot
server answers. No database access, no Odoo model.

The bot keeps the conversation in a thread of its own, so a turn sends only
what the bot was not given yet (bot_api_message), and one turn is one exchange
(bot_api_exchange): the POST, the polls while the bot works, a second POST
after a busy thread, and the same turn again as a new thread when the bot no
longer knows the thread.

The bot's server (OpenMausBot 0.1.169, server/bot-api.js) answers:

- 200 ``{"reply", "thread"}``: the answer;
- 202 ``{"thread", "status": "working"}``: not done within ``wait``; read it
  with ``GET <url>?thread=<id>``;
- 202 ``{"thread", "status": "needs_approval"}``: the bot's model asked its
  owner a question; that thread never answers again (every later POST is 409);
- 401 a wrong key; 403 the Bot API is off, or the bot's AI cannot take calls;
- 404 ``no such thread``; 409 ``{"thread", "status": "working"}`` a turn of
  that thread still runs; 409 ``{"error"}`` the bot is at its limit;
- 429 ten messages a minute per key (polls are not counted); 502 the bot's
  model failed.
"""

import hashlib
import json
import re
import time
from urllib.parse import urlsplit

import requests

BACKEND_BOT_API = 'bot_api'

BOT_API_DEFAULT_TIMEOUT = 120  # seconds, a new connection (as n8n)
BOT_API_MAX_UNITS = 20000  # UTF-16 code units of one message (the server counts a JavaScript string)
BOT_API_MAX_WAIT = 50  # seconds the bot may hold one POST (a Cloudflare tunnel cuts a request near 100 s)
BOT_API_POST_GRACE = 10  # seconds the POST is read beyond ``wait``
BOT_API_POLL_SECONDS = 2
BOT_API_POLL_READ_TIMEOUT = 15
BOT_API_CONNECT_TIMEOUT = 10

BOT_FIRST_LINE = '[Odoo 對話 %s]'
BOT_CONTEXT_OPEN = '[對話背景]'
BOT_CONTEXT_CLOSE = '[/對話背景]'
BOT_RECORD_OPEN = '[對話紀錄]'
BOT_RECORD_CLOSE = '[/對話紀錄]'
BOT_USER_PREFIX = '使用者：'
BOT_ASSISTANT_PREFIX = '助理：'
BOT_FILE_LINE = '[附件] %s（%s，%s）'
BOT_FILE_NOTE = '[附件說明] 這個後端只收文字，檔案內容沒有送出。'
BOT_CUT_MARK = '…'

# …/hooks/api/bots/<bot id>/messages (the server's own route)
_BOT_API_PATH_RE = re.compile(r'/hooks/api/bots/[A-Za-z0-9_-]{1,128}/messages/?\Z')
_THREAD_RE = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
# The lines that open and close a block, and the start of the first line: never left as they are in a text
# somebody wrote (see _plain)
_BLOCK_MARKS = (BOT_CONTEXT_OPEN, BOT_CONTEXT_CLOSE, BOT_RECORD_OPEN, BOT_RECORD_CLOSE, BOT_FIRST_LINE.split('%s')[0])
_BLANK_LINES_RE = re.compile(r'\n[^\S\n]*(?:\n[^\S\n]*)+')


class BotApiInvalid(ValueError):
    """The bot's server answered, but not with an answer the contract accepts
    (a fixed text, never the upstream body)."""


class _ThreadEnded(Exception):
    """A poll found that the thread will not answer: it is gone (HTTP 404) or
    waits for its owner (needs_approval)."""

    def __init__(self, response=None):
        super().__init__('the thread ended')
        self.response = response  # the HTTP 404 answer; None for needs_approval


def bot_api_url_ok(url):
    """True when ``url`` is a Bot API address: its path ends with
    ``/hooks/api/bots/<bot id>/messages`` and it has no query."""
    try:
        parts = urlsplit((url or '').strip())
    except ValueError:
        return False
    return bool(parts.hostname) and not parts.query and not parts.fragment \
        and bool(_BOT_API_PATH_RE.search(parts.path or ''))


def bot_thread_key(connection_id, url):
    """What a stored thread belongs to (contract 3.15): ``<connection id>:<first
    16 hex digits of the SHA-256 of the endpoint URL>``."""
    return '%s:%s' % (connection_id, hashlib.sha256((url or '').strip().encode()).hexdigest()[:16])


def utf16_units(text):
    """The length the bot's server counts: UTF-16 code units."""
    return len(text.encode('utf-16-le')) // 2


def _plain(text, one_block=False):
    """A text somebody wrote, as it is sent: the block marks and the start of the first line get full-width
    brackets, so no text can open or close a block (contract 3.15); with ``one_block`` (a paragraph of the record
    block) its empty lines are removed too, so it cannot start another paragraph."""
    text = text or ''
    for mark in _BLOCK_MARKS:
        if mark in text:
            text = text.replace(mark, mark.replace('[', '［').replace(']', '］'))
    if one_block:
        text = _BLANK_LINES_RE.sub('\n', text.strip('\n'))
    return text


def bot_file_line(name, mimetype, size):
    """``[附件] <name>（<mimetype>，<size>）``: a file is named, never linked. The name is written by a person: it is
    one line, and cannot open or close a block."""
    return BOT_FILE_LINE % (_plain(' '.join((name or '').split())) or 'file', mimetype or 'application/octet-stream',
                            size)


def _paragraph(entry):
    text = _plain(entry.get('text'), one_block=True)
    if entry.get('role') == 'assistant':
        head = BOT_ASSISTANT_PREFIX + text
    elif entry.get('labelled'):
        head = text  # the speaker label stands for the prefix
    else:
        head = BOT_USER_PREFIX + text
    return '\n'.join([head] + list(entry.get('files') or ()))


def bot_api_message(session_id, context, earlier, current, new_thread):
    """The ``message`` of one turn (contract 3.15).

    Args:
        session_id (str): the session id of the conversation
        context (list of str): the context lines of this turn: everything the
            product has for a new thread, only the event lines the bot was
            not given yet for a known one
        earlier (list of dict): the earlier messages the bot was not given,
            oldest first: ``{'role': 'user' | 'assistant', 'text', 'labelled'
            (the text starts with a speaker label), 'files' (file lines)}``
        current (dict): the message being answered: ``{'text', 'files'}``
        new_thread (bool): the first message of a thread

    A known thread with nothing earlier and no context gets the text alone.
    Longer than BOT_API_MAX_UNITS: the oldest earlier messages are left out
    first, then the context block, then the end of the text of the message
    being answered.
    """
    files = list(current.get('files') or ())
    tail = files + ([BOT_FILE_NOTE] if files else [])
    paragraphs = [_paragraph(entry) for entry in earlier]
    context = [_plain(line) for line in (context or ()) if line]  # a title or a name is written by people too

    def render(paragraphs, context, text):
        parts = []
        if new_thread:
            parts.append(BOT_FIRST_LINE % session_id)
        if context:
            parts.append('\n'.join([BOT_CONTEXT_OPEN] + context + [BOT_CONTEXT_CLOSE]))
        if paragraphs:
            parts.append('\n'.join([BOT_RECORD_OPEN, '\n\n'.join(paragraphs), BOT_RECORD_CLOSE]))
        parts.append('\n'.join(([text] if text else []) + tail))
        return '\n\n'.join(part for part in parts if part)

    text = _plain(current.get('text'))
    message = render(paragraphs, context, text)
    while paragraphs and utf16_units(message) > BOT_API_MAX_UNITS:
        paragraphs = paragraphs[1:]
        message = render(paragraphs, context, text)
    if context and utf16_units(message) > BOT_API_MAX_UNITS:
        context = []
        message = render(paragraphs, context, text)
    if utf16_units(message) > BOT_API_MAX_UNITS:
        # the room left for the text, in UTF-16 code units; a character is never cut in two
        room = BOT_API_MAX_UNITS - utf16_units(render(paragraphs, context, BOT_CUT_MARK))
        kept = text.encode('utf-16-le')[:max(0, room) * 2].decode('utf-16-le', errors='ignore')
        message = render(paragraphs, context, kept + BOT_CUT_MARK)
    return message


def _json_object(response):
    """The JSON object of an answer, or None (not JSON, or not an object)."""
    try:
        data = response.json()
    except (ValueError, requests.RequestException):
        return None
    return data if isinstance(data, dict) else None


def _close(response):
    close = getattr(response, 'close', None)
    if close:
        close()


def _http_error(response):
    return requests.HTTPError('HTTP %s' % response.status_code, response=response)


def _thread_id(data):
    """The thread id of an answer, or None."""
    thread = data.get('thread') if data else None
    return thread if isinstance(thread, str) and _THREAD_RE.match(thread) else None


def _accept_reply(data, state):
    """The reply text of an HTTP 200 answer; the thread is now the conversation's (also when the answer has no
    reply text: the bot took the message in that thread)."""
    if data is None:
        raise BotApiInvalid('invalid response: not a JSON object')
    thread = _thread_id(data)
    if not thread:
        raise BotApiInvalid('invalid response: no thread id')
    state.update(thread=thread, accepted=True)
    reply = data.get('reply')
    if not isinstance(reply, str):
        raise BotApiInvalid('invalid response: no reply text')
    return reply


def _no_retry(error):
    error.no_retry = True
    return error


def _poll(url, key, thread, deadline, state, busy=False):
    """Read a working thread every BOT_API_POLL_SECONDS until it no longer works.

    Returns the JSON object of the HTTP 200 answer. With ``busy`` (the thread
    still writes the answer of an earlier turn), an HTTP 502 also ends the
    wait (that turn's model failed: the thread is free): None.

    A poll that cannot be sent or read is tried again at the next interval
    (the GET changes nothing). Raises requests.ReadTimeout at the deadline,
    _ThreadEnded when the thread is gone or waits for its owner,
    requests.HTTPError (never retried) for any other status, BotApiInvalid for
    another body."""
    headers = {'Authorization': 'Bearer %s' % key}
    while True:
        time.sleep(BOT_API_POLL_SECONDS)
        left = deadline - time.time()
        if left <= 0:
            raise requests.ReadTimeout('the bot was still working at the deadline')
        try:
            response = requests.get(url, params={'thread': thread}, headers=headers, allow_redirects=False,
                                    timeout=(min(BOT_API_CONNECT_TIMEOUT, left),
                                             min(BOT_API_POLL_READ_TIMEOUT, left)))
        except requests.RequestException:
            continue  # not sent, or cut while it was read: the next poll, until the deadline
        try:
            status = response.status_code
            state['http_status'] = status
            data = _json_object(response)
            if status == 200:
                return data
            if status == 202 and data and data.get('status') == 'working':
                continue
            if status == 202 and data and data.get('status') == 'needs_approval':
                raise _ThreadEnded()
            if status == 202:
                raise BotApiInvalid('invalid response: unknown status')
            if status == 404:
                raise _ThreadEnded(response)
            if status == 502 and busy:
                return None
            # any other status ends the turn (contract 3.15), also one the POST would be retried for (429, 503):
            # the bot may have the message already
            raise _no_retry(_http_error(response))
        finally:
            _close(response)


def bot_api_exchange(url, key, texts, state, deadline):
    """One turn with the bot (contract 3.15): returns the reply text as the
    bot wrote it (not cleaned).

    Args:
        url (str): the Bot API address
        key (str): the ``bak_…`` key, sent as ``Authorization: Bearer``
        texts (dict): ``{'known': message for the stored thread, 'new': the
            same turn as the first message of a new thread}``
        state (dict): ``{'thread': the stored thread or None, 'accepted':
            False, 'forgotten': False}``; changed in place, also when the
            exchange fails: ``thread`` is the thread the conversation has now,
            ``accepted`` says the bot was given the message in it,
            ``forgotten`` that the stored thread is no longer usable,
            ``payload`` is the last body sent (for the call log) and
            ``http_status`` the last HTTP status received
        deadline (float): time.time() by which the answer must be there

    Raises:
        requests.HTTPError: a status the contract does not handle (its
            ``response`` is the answer)
        requests.Timeout: no answer before the deadline
        requests.RequestException: the POST could not be sent or read
        BotApiInvalid: an answer that is not one (also needs_approval)

    An error with ``no_retry = True`` must not be retried by the product: the
    bot may have the message already (a failed poll), or the turn was already
    posted a second time (a thread that is busy again).
    """
    headers = {'Content-Type': 'application/json', 'Authorization': 'Bearer %s' % key}
    resent = waited = False
    while True:
        left = deadline - time.time()
        if left <= 0:
            raise requests.ReadTimeout('no time left before the deadline')
        thread = state.get('thread')
        payload = {'message': texts['known'] if thread else texts['new']}
        if thread:
            payload['thread'] = thread
        wait = max(1, min(BOT_API_MAX_WAIT, int(left) - 1))
        payload['wait'] = wait
        state['payload'] = payload
        body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        response = requests.post(url, data=body, headers=headers, allow_redirects=False,
                                 timeout=(min(BOT_API_CONNECT_TIMEOUT, left),
                                          max(1.0, min(left, wait + BOT_API_POST_GRACE))))
        try:
            status = response.status_code
            state['http_status'] = status
            data = _json_object(response)
            if status == 200:
                return _accept_reply(data, state)
            if status == 202:
                accepted = _thread_id(data)
                if not accepted:
                    raise BotApiInvalid('invalid response: accepted without a thread id')
                state.update(thread=accepted, accepted=True)
                if data.get('status') == 'needs_approval':
                    state.update(thread=None, accepted=False, forgotten=True)
                    raise BotApiInvalid('the bot asked its owner: this thread cannot answer')
                if data.get('status') != 'working':
                    raise BotApiInvalid('invalid response: unknown status')
                try:
                    return _accept_reply(_poll(url, key, accepted, deadline, state), state)
                except _ThreadEnded as ended:
                    state.update(thread=None, accepted=False, forgotten=True)
                    if ended.response is not None:
                        raise _no_retry(_http_error(ended.response))
                    raise BotApiInvalid('the bot asked its owner: this thread cannot answer')
            if status == 404 and thread and not resent:
                # the bot no longer knows the thread: the same turn at once, as a new thread
                state.update(thread=None, accepted=False, forgotten=True)
                resent = True
                continue
            if status == 409 and thread and data and data.get('status') == 'working':
                if waited:
                    raise _no_retry(_http_error(response))  # busy again after the one second POST
                # the answer of an earlier turn is still being written: wait for it (never posted), post again
                waited = True
                try:
                    _poll(url, key, thread, deadline, state, busy=True)
                except _ThreadEnded:
                    # gone, or stuck on a question to its owner: the turn goes on as a new thread
                    state.update(thread=None, accepted=False, forgotten=True)
                    resent = True
                continue
            raise _http_error(response)
        finally:
            _close(response)
