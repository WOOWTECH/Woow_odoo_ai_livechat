# -*- coding: utf-8 -*-
"""Live Chat channel: the AI assistant that answers its visitors.

18.0.2.0.0: the AI is configured in two layers, aligned with Discuss AI and
Project AI. A system administrator sets up 「AI 連線」 (``im_livechat.ai.connection``:
LiteLLM or n8n, URL, key, model, timeout, retries, documents, content
logging) and 「AI 助理」 (``im_livechat.ai.assistant``: the name visitors see,
avatar, bot partner, prompt, error message, history length) and ticks
「可用在 Live Chat」. A Live Chat manager picks one of those assistants on the
channel's 「AI 助理」 tab and turns the AI on; the channel keeps the switch,
the welcome and handoff texts, the pause and wait minutes and the keywords.
Odoo records, forwards and manages the conversation; the backend does
everything else (persona, tools, product data, moderation, permissions).

Wire format (docs/PROTOCOL.md), aligned with Discuss AI and Project AI:

- LiteLLM (``openai``): ``POST {url}/chat/completions`` with
  ``Authorization: Bearer <key>``, body ``model``, ``messages`` (start and
  end with a user turn), ``user`` (session id) and ``metadata`` (strings, no
  email). No tools, no temperature, no max_tokens; not streamed.
- n8n: ``POST {url}`` with ``X-Woow-Timestamp`` and ``X-Woow-Signature:
  sha256=HMAC(secret, "<ts>.<raw body>")`` when a signing secret is set (never
  sent). The body carries ``assistant``, ``surface`` and the Live Chat
  channel as ``contact``, plus the n8n Chat Trigger fields ``action`` /
  ``sessionId`` / ``chatInput``. The answer is ``reply`` / ``replies`` /
  ``skip``, or the AI Agent's ``output``.

Visitor attachments go to the backend as they are, no text extraction:
LiteLLM gets images as ``image_url`` data URIs and, in the connection's 'file'
document mode, documents as ``file`` parts; everything else, and n8n always,
gets signed download URLs (``/im_livechat_ai/attachment/<id>/<expires>.<hmac>``,
valid 1 hour). See discuss_channel.py for the limits.
"""

import bisect
import json
import logging
import re
import time
from datetime import timedelta
from urllib.parse import urlsplit

import requests

from odoo import api, fields, models, SUPERUSER_ID
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY
from odoo.tools import SQL, clean_context

from ..tools.backend import (  # noqa: F401 - endpoint_url_allowed and n8n_signature_headers are re-exported
    BACKEND_BOT_API,
    BACKEND_N8N,
    BACKEND_OPENAI,
    endpoint_url_allowed,
    exception_frames,
    json_dumps,
    one_line_name,
    n8n_signature_headers,
    request_not_sent,
)
from ..tools.bot_api import BotApiInvalid, bot_api_exchange, bot_api_message, bot_file_line, bot_thread_key
from ..tools.markdown import markdown_to_html
from .ai_assistant import DEFAULT_BOT_XMLID, bot_avatar
from .ai_connection import (
    CONNECT_TIMEOUT,
    LITELLM_DEFAULT_TIMEOUT,
    MAX_MAX_RETRIES,
    MAX_TIMEOUT,
    N8N_DEFAULT_TIMEOUT,
    TEST_TIMEOUT,
)
from .discuss_channel import (AUTHOR_BOT, AUTHOR_OPERATOR, AUTHOR_VISITOR, human_size, plan_file_parts,
                              redact_base64, strip_handoff_marker, strip_speaker_labels, strip_template_lines)

_logger = logging.getLogger(__name__)

SYSTEM_GROUP = 'base.group_system'
# Kept for one version on upgraded databases (rollback copy of the 18.0.1.x key): the column
# is not an ORM field any more; neutralize.sql and the uninstall hook clear / drop it.
TOKEN_COLUMN = 'ai_api_token_secret'

# Timeouts (seconds, one answer, retries included): see ai_connection.py.
LLM_REQUEST_TIMEOUT = LITELLM_DEFAULT_TIMEOUT
N8N_REQUEST_TIMEOUT = N8N_DEFAULT_TIMEOUT
MAX_REQUEST_TIMEOUT = MAX_TIMEOUT
N8N_TEST_TIMEOUT = TEST_TIMEOUT
LLM_MAX_RETRIES = MAX_MAX_RETRIES  # retries after the first call
LLM_RETRY_BACKOFF = (3, 10)  # seconds before retry 1 and retry 2
RETRY_STATUSES = (429, 503)  # the only HTTP answers that are retried (every backend)
# A Bot API backend also answers HTTP 409 when the bot is at the limit of conversations it may run: retried the
# same way (contract 3.15; the 409 of a busy thread is handled inside the exchange, tools/bot_api.py)
BOT_API_RETRY_STATUSES = RETRY_STATUSES + (409,)
N8N_RETRY_STATUSES = RETRY_STATUSES
# HTTP answers to a LiteLLM request with file parts that start the file fallback (contract 3.7): the model, or the
# route LiteLLM picked, could not read a file.
FILE_FALLBACK_STATUSES = (400, 413, 415, 422, 500)
# A fallback request is not started with less time than this left before the answer's deadline (contract 3.7).
FILE_FALLBACK_MIN_SECONDS = 1
MAX_N8N_REPLIES = 10
MAX_HANDOFF_REASON_LENGTH = 300  # characters of n8n "handoff_reason" kept
METADATA_MAX_KEYS = 16
METADATA_MAX_VALUE = 512
MAX_LOG_ERROR_LENGTH = 300
MAX_LOG_PAYLOAD = 200000  # characters
# The server warning about a channel whose AI cannot answer: at most once per
# channel and process in this many seconds (a flood of visitor messages must
# not flood the log).
BLOCKED_WARNING_SECONDS = 600
# Operator alerts of a channel (cannot answer, too many unfinished replies, a
# kind of failure): at most one per channel (and kind) in this window.
ALERT_WINDOW_MINUTES = 10
# The two cannot-answer alerts of a channel, each with its own period flag and
# time (one does not hide the other): {kind: (flag field, time field)}
ALERT_KINDS = {
    'blocked': ('ai_blocked_alert_sent', 'ai_blocked_alert_at'),  # the AI is on but cannot answer
    'full': ('ai_full_alert_sent', 'ai_full_alert_at'),  # the caps of unfinished replies refuse messages
}
# Technical fields of a channel that only system administrators may set
ALERT_FIELDS = tuple(name for names in ALERT_KINDS.values() for name in names)

# --- Visitor-facing defaults (English source, translated; stored values are kept) ---
DEFAULT_ERROR_MESSAGE = (
    'Sorry, the AI assistant cannot answer right now. Please try again later, or leave your contact details '
    'and our team will get back to you as soon as possible.'
)
# The 18.0.1.0.x default; the 18.0.1.1.0 post-migration replaced it.
LEGACY_ERROR_MESSAGE = (
    'Sorry, the AI assistant is temporarily unavailable. '
    'Please try again later or leave your contact information.'
)
# Handoff keywords are an optional pre-filter (owner decision 40): empty by
# default, the backend decides the handoff ([[handoff]] / n8n "handoff").
# Odoo does not ask a woowtechbot / MausBot bot to decide it, so for the Bot
# API an empty field means this list (18.0.2.4.0).
# The 18.0.1.1.0 default list, cleared by the 18.0.1.2.0 migration where a
# channel still has it; also the example in the help text.
HANDOFF_KEYWORDS_1_1_0 = (
    '找真人,真人客服,轉真人,轉人工,人工客服,找客服,聯絡客服,我要客服,'
    'human agent,talk to a human,real person,live agent'
)
# The earlier default; the 18.0.1.1.0 post-migration replaced it.
LEGACY_HANDOFF_KEYWORDS = '真人,客服,人工,真人客服,human,agent,operator'
DEFAULT_HANDOFF_MESSAGE = 'We have notified our team. Please wait a moment.'
# The answer to a handoff request while no operator is online (18.0.2.4.0): nobody can take over, so the visitor
# is asked for contact details and the AI keeps answering.
DEFAULT_OFFLINE_HANDOFF_MESSAGE = (
    'Nobody from our team is online right now. Please leave your name and a phone number or email address here; '
    'we will contact you when we are back. Meanwhile I can keep answering your questions.'
)
DEFAULT_HANDOFF_PAUSE_MINUTES = 30  # after an operator's reply
DEFAULT_HANDOFF_WAIT_MINUTES = 10  # after a visitor's handoff request, then the AI resumes
MAX_HANDOFF_PAUSE_MINUTES = 1440
# One-time bot reply to the first visitor message during a handoff wait;
# %(minutes)s is replaced with the wait minutes.
DEFAULT_PAUSE_NOTICE = (
    'We have notified our team. Please wait a moment. If nobody can answer, the AI assistant will continue '
    'in %(minutes)s minutes.'
)
# Welcome message of AI-enabled channels (AI disclosure).
DEFAULT_WELCOME_MESSAGE = (
    'Hello, I am the AI customer service assistant. How can I help you? To talk to a person, type '
    '"talk to a human".'
)
# Channel field -> its default text
DEFAULT_TEXTS = {
    'ai_welcome_message': DEFAULT_WELCOME_MESSAGE,
    'ai_handoff_message': DEFAULT_HANDOFF_MESSAGE,
    'ai_pause_notice': DEFAULT_PAUSE_NOTICE,
    'ai_offline_handoff_message': DEFAULT_OFFLINE_HANDOFF_MESSAGE,
}
DEFAULT_BOT_NAME = 'AI Customer Service Assistant'
LEGACY_BOT_NAME = 'AI Assistant'  # the 18.0.1.0.x default, renamed by the 18.0.1.1.0 migration
# Only Live Chat managers configure the AI of a channel; the ai_* fields are
# neither readable nor writable for operators, employees, portal or public.
AI_CONFIG_GROUP = 'im_livechat.im_livechat_group_manager'

STATE_OFF = 'off'
STATE_OK = 'ok'
STATE_BLOCKED = 'blocked'

# Keywords made only of these characters (English words or phrases) must
# match as whole words, case-insensitive, with any whitespace between the
# words ("live agent" does not match "olive agents"); others (e.g. Chinese)
# match anywhere in the text.
_WORD_CHARS_RE = re.compile(r"^[0-9a-z_' \-]+$")
_PAUSE_NOTICE_PLACEHOLDER_RE = re.compile(r'%\(minutes\)[sd]')

# Reasoning blocks and special tokens some models leave in the answer. _THINK_RE is the rule; it is applied by
# _strip_think_pairs, in linear time (the pattern itself rescans to the end of the text for every opener that has
# no closer, which a long answer could use to hold the worker for seconds).
_THINK_RE = re.compile(r'<(think|thinking)>.*?</\1\s*>', re.DOTALL | re.IGNORECASE)
_THINK_OPENER_RE = re.compile(r'<(think|thinking)>', re.IGNORECASE)
_THINK_CLOSER_RE = re.compile(r'</(think|thinking)\s*>', re.IGNORECASE)
_THINK_OPEN_RE = re.compile(r'<(?:think|thinking)>.*$', re.DOTALL | re.IGNORECASE)
_THINK_CLOSE_RE = re.compile(r'^.*?</(?:think|thinking)\s*>', re.DOTALL | re.IGNORECASE)
# The name of a special token such as <|im_end|>: 1 to 40 ASCII letters, digits or "_" (see _drop_special_tokens)
_SPECIAL_TOKEN_NAME = frozenset('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_')
_SPECIAL_TOKEN_MAX_NAME = 40
# strip_think passes of clean_answer: removing a reasoning block can join the halves of a special token
MAX_CLEAN_PASSES = 8

# {livechat channel id: time.monotonic() of the last "cannot answer" warning} (this process)
_BLOCKED_WARNED = {}
_FULL_WARNED = {}  # the same for the cap of unfinished reply jobs


class _NobodyAlerted(Exception):
    """The alert reached nobody: its claim is undone."""


class LLMNotConfigured(Exception):
    """The channel has no usable AI assistant or connection (URL, key or model missing, URL not allowed)."""


class LLMInvalidResponse(ValueError):
    """The backend answered 200 but not with the expected JSON shape."""


class LLMEmptyResponse(ValueError):
    """The backend answered with no visible content."""


def _think_name(match):
    """'think' or 'thinking' for a match of the tag name. By its length, not
    by lower(): the pattern ignores case with Unicode folding, so it matches
    'thınk' (dotless i) or 'thİnk', whose lower() is neither name."""
    return 'thinking' if len(match.group(1)) == 8 else 'think'


def _strip_think_pairs(text):
    """``_THINK_RE.sub('', text)`` in linear time: each opener is paired with
    the nearest closer of the same name after it, leftmost first."""
    closers = {'think': [], 'thinking': []}
    for match in _THINK_CLOSER_RE.finditer(text):
        closers[_think_name(match)].append((match.start(), match.end()))
    starts = {name: [start for start, _end in found] for name, found in closers.items()}
    parts, position = [], 0
    for match in _THINK_OPENER_RE.finditer(text):
        if match.start() < position:
            continue  # inside a block already removed
        name = _think_name(match)
        index = bisect.bisect_left(starts[name], match.end())
        if index == len(starts[name]):
            continue  # no closer of this name after it (an unclosed block is removed below)
        parts.append(text[position:match.start()])
        position = closers[name][index][1]
    parts.append(text[position:])
    return ''.join(parts)


def _drop_special_tokens(text):
    """Remove special tokens such as ``<|im_end|>`` (``<|``, 1 to 40 ASCII letters, digits or ``_``, ``|>``),
    also those that removing an inner one forms (``<|<|x|>x|>``): one pass, each ``|>`` is checked against what
    was kept so far. Linear in the length of the text (the same rule as Discuss AI and Project AI)."""
    if '|>' not in text:
        return text
    kept = []
    for char in text:
        kept.append(char)
        if char != '>' or len(kept) < 5 or kept[-2] != '|':
            continue
        name_end = len(kept) - 3  # the last character of the name
        start = name_end
        while start >= 0 and name_end - start < _SPECIAL_TOKEN_MAX_NAME and kept[start] in _SPECIAL_TOKEN_NAME:
            start -= 1
        if 1 <= start < name_end and kept[start] == '|' and kept[start - 1] == '<':
            del kept[start - 1:]
    return ''.join(kept)


def strip_think(text):
    """Remove reasoning blocks (<think>, <thinking>, also unclosed) and special tokens."""
    if not text:
        return ''
    text = _drop_special_tokens(text)
    text = _strip_think_pairs(text)
    text = _THINK_OPEN_RE.sub('', text)
    text = _THINK_CLOSE_RE.sub('', text)
    return text.strip()


def clean_answer(text):
    """A text of the AI as it is posted (contract 3.14): strip_think until it changes nothing more (removing a
    reasoning block can join the halves of a special token, ``<|im<think>x</think>_end|>``; at most
    MAX_CLEAN_PASSES passes), the template lines at its end (strip_template_lines, contract v1.4), the speaker
    labels at its start (strip_speaker_labels), and the template lines again (a label may have stood before a
    template word). Applied to every reply text: the LiteLLM answer, the n8n ``reply`` / ``replies`` / ``output``,
    and again after the [[handoff]] marker is removed."""
    text = strip_think(text)
    for _pass in range(MAX_CLEAN_PASSES):
        again = strip_think(text)
        if again == text:
            break
        text = again
    text = strip_template_lines(text)
    return strip_template_lines(strip_speaker_labels(text))


def openai_reply_text(data):
    """Reply text of a (non-streamed) chat completion."""
    if not isinstance(data, dict) or not isinstance(data.get('choices'), list) or not data['choices']:
        raise LLMInvalidResponse("Invalid API response: no 'choices' field")
    choice = data['choices'][0] if isinstance(data['choices'][0], dict) else {}
    content = (choice.get('message') or {}).get('content')
    if isinstance(content, list):
        content = '\n'.join(
            part.get('text') or '' for part in content
            if isinstance(part, dict) and part.get('type') in ('text', 'output_text'))
    if content is not None and not isinstance(content, str):
        raise LLMInvalidResponse('Invalid API response: content is not text')
    # a label the model copied from the history is never posted (contract 3.14): an answer of labels only is empty
    return clean_answer(content or '')


def n8n_replies(data):
    """n8n answer -> (list of reply texts, skip).

    Accepted: ``{"reply": {"text": …}}``, ``{"reply": "text"}``,
    ``{"replies": [{"text": …}, "text", …]}`` (at most 10 are used),
    ``{"skip": true}``, the n8n AI Agent / Chat Trigger answer
    ``{"output": "text"}``, and the same wrapped in an n8n item list
    ``[{…}]``. Anything else raises LLMInvalidResponse. Reply attachments
    are not supported (only the text is posted).

    With ``"handoff": true`` (n8n_handoff) the text is optional and
    ``skip`` is ignored: ``{"handoff": true}`` alone gives no text."""
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]  # "Respond to Webhook" with all incoming items
    if not isinstance(data, dict):
        raise LLMInvalidResponse('invalid response: not a JSON object')
    handoff = data.get('handoff') is True
    if handoff and not any(key in data for key in ('reply', 'replies', 'output')):
        return [], False
    if data.get('skip') is True and not handoff:
        return [], True
    if 'replies' in data:
        raw = data['replies']
        if not isinstance(raw, list):
            raise LLMInvalidResponse("invalid response: 'replies' is not a list")
    elif 'reply' in data:
        raw = [data['reply']]
    elif 'output' in data:
        if not isinstance(data['output'], str):
            raise LLMInvalidResponse("invalid response: 'output' is not a string")
        raw = [data['output']]
    else:
        raise LLMInvalidResponse("invalid response: no 'reply', 'replies', 'skip' or 'output'")
    texts = []
    for item in raw[:MAX_N8N_REPLIES]:
        if isinstance(item, str):
            item = {'text': item}
        if not isinstance(item, dict):
            raise LLMInvalidResponse('invalid response: reply is not an object')
        text = item.get('text') or ''
        if not isinstance(text, str):
            raise LLMInvalidResponse('invalid response: reply text is not a string')
        text = clean_answer(text)  # contract 3.14: no copied label at the start
        if text:
            texts.append(text)
    if not texts and not handoff:
        raise LLMEmptyResponse('empty reply')
    return texts, False


def n8n_handoff(data):
    """(handoff, reason) of an n8n answer: ``"handoff": true`` (the JSON
    boolean) at the top level or in the first item of an item list, and the
    optional ``"handoff_reason"`` string (white space collapsed, at most 300
    characters kept)."""
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]
    if not isinstance(data, dict) or data.get('handoff') is not True:
        return False, None
    reason = data.get('handoff_reason')
    reason = ' '.join(reason.split())[:MAX_HANDOFF_REASON_LENGTH] if isinstance(reason, str) else ''
    return True, reason or None


def review_handoff(texts, handoff=False):
    """Remove [[handoff]] markers from the reply texts (the visitor never
    sees them); a marker in any text hands over. A speaker label the marker
    stood before is removed too (contract 3.14: an answer never starts with
    one). Texts left empty are dropped. Returns (texts, handoff)."""
    kept = []
    for text in texts:
        text, found = strip_handoff_marker(text)
        handoff = handoff or found
        if found:
            text = clean_answer(text)  # what the marker stood between, or before, is the text now
        if text:
            kept.append(text)
    return kept, handoff


def usage_tokens(usage):
    """(prompt, completion, total) tokens of an OpenAI ``usage`` object."""
    def number(value):
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0
    if not isinstance(usage, dict):
        return 0, 0, 0
    prompt = number(usage.get('prompt_tokens')) or number(usage.get('input_tokens'))
    completion = number(usage.get('completion_tokens')) or number(usage.get('output_tokens'))
    total = number(usage.get('total_tokens')) or prompt + completion
    return prompt, completion, total


def log_status(error):
    """Call log status of a failed answer (the contract's keys)."""
    if isinstance(error, requests.HTTPError):
        return 'http_error'
    if isinstance(error, requests.Timeout):
        return 'timeout'
    if isinstance(error, (LLMInvalidResponse, LLMEmptyResponse)):
        return 'invalid_response'
    return 'error'


class ImLivechatChannel(models.Model):
    """Live Chat channel answered by an AI assistant."""
    _inherit = 'im_livechat.channel'

    def _default_ai_handoff_message(self):
        return self.env._('We have notified our team. Please wait a moment.')

    def _default_ai_pause_notice(self):
        return self.env._('We have notified our team. Please wait a moment. If nobody can answer, the AI '
                          'assistant will continue in %(minutes)s minutes.')

    def _default_ai_welcome_message(self):
        return self.env._('Hello, I am the AI customer service assistant. How can I help you? To talk to a '
                          'person, type "talk to a human".')

    def _default_ai_offline_handoff_message(self):
        return self.env._('Nobody from our team is online right now. Please leave your name and a phone number or '
                          'email address here; we will contact you when we are back. Meanwhile I can keep answering '
                          'your questions.')

    # --- AI (Live Chat managers) ---
    ai_enabled = fields.Boolean(
        string='Answer With AI',
        groups=AI_CONFIG_GROUP,
        default=False,
        help='Answer the visitors of this channel with its AI assistant.',
    )
    ai_assistant_id = fields.Many2one(
        'im_livechat.ai.assistant', string='AI Assistant', groups=AI_CONFIG_GROUP,
        ondelete='restrict', index='btree_not_null', domain=[('livechat_selectable', '=', True)],
        help='The AI assistant that answers the visitors: one of the assistants a system administrator made '
             'available in Live Chat (Live Chat > Configuration > AI Assistants).',
    )
    ai_assistant_description = fields.Text(
        string='AI Assistant Description', related='ai_assistant_id.description', readonly=True,
        groups=AI_CONFIG_GROUP)
    ai_state = fields.Selection(
        [(STATE_OFF, 'Off'), (STATE_OK, 'Ready'), (STATE_BLOCKED, 'Blocked')],
        string='AI Status', compute='_compute_ai_state', groups=AI_CONFIG_GROUP,
        help='Off: the AI does not answer this channel. Ready: the AI answers the visitors. Blocked: the AI '
             'is on but cannot answer; see why below.')
    ai_state_reason = fields.Text(string='AI Status Details', compute='_compute_ai_state', groups=AI_CONFIG_GROUP)
    ai_customer_safe_warning = fields.Boolean(string='Connection Not Safe for Customers', compute='_compute_ai_state',
                                              groups=AI_CONFIG_GROUP)
    ai_handoff_pause_minutes = fields.Integer(
        string='Pause After Human Reply (minutes)',
        groups=AI_CONFIG_GROUP,
        default=DEFAULT_HANDOFF_PAUSE_MINUTES,
        help='When an operator posts in a conversation, the AI stops answering that '
             'conversation for this many minutes; every further operator message '
             'extends the pause again (1-1440).',
    )
    ai_handoff_wait_minutes = fields.Integer(
        string='Wait For Human After Handoff Request (minutes)',
        groups=AI_CONFIG_GROUP,
        default=DEFAULT_HANDOFF_WAIT_MINUTES,
        help='When the visitor asks for a human, the AI waits this many minutes for '
             'an operator. If no operator replies in that time, the AI answers the '
             'messages the visitor sent meanwhile (1-1440).',
    )
    ai_handoff_keywords = fields.Char(
        string='Human Handoff Keywords',
        groups=AI_CONFIG_GROUP,
        help='Optional, empty by default: the AI backend decides when the visitor wants '
             'a human (it ends its reply with [[handoff]], n8n answers "handoff": true). '
             'Comma-separated words or phrases checked before the backend is called: when '
             'a visitor message contains one of them, the AI sends the handoff message at '
             'once without calling the backend, waits for an operator and notifies the '
             'operators. Chinese entries match anywhere in the message; English entries '
             'match whole words or phrases only, case-insensitive. Example: human agent,'
             'talk to a human. With a woowtechbot / MausBot connection an empty field '
             'means the built-in list, because the bot does not decide the handoff.',
    )
    ai_pause_notice = fields.Text(
        string='Waiting Notice',
        groups=AI_CONFIG_GROUP,
        default=_default_ai_pause_notice,
        help='Sent once to the first visitor message written while the AI waits for '
             'an operator after a handoff request. %(minutes)s is replaced with the '
             'wait minutes.',
    )
    ai_welcome_message = fields.Text(
        string='AI Welcome Message',
        groups=AI_CONFIG_GROUP,
        default=_default_ai_welcome_message,
        help='Shown as the welcome message of the chat window while AI is enabled '
             '(instead of the channel welcome message), so visitors know they are '
             'talking to an AI.',
    )
    ai_handoff_message = fields.Text(
        string='Handoff Message',
        groups=AI_CONFIG_GROUP,
        default=_default_ai_handoff_message,
        help='Sent to the visitor when they ask for a human operator',
    )
    ai_answer_offline = fields.Boolean(
        string='Answer When No Operator Is Online',
        groups=AI_CONFIG_GROUP,
        default=True,
        help='Visitors see the chat button and get AI answers also while no operator of the channel is online. '
             'A visitor who asks for a human then is asked for contact details, the operators are notified, and '
             'the AI keeps answering. When unticked, the chat button is hidden while no operator is online.',
    )
    ai_offline_handoff_message = fields.Text(
        string='Handoff Message (Nobody Online)',
        groups=AI_CONFIG_GROUP,
        default=_default_ai_offline_handoff_message,
        help='Sent to the visitor who asks for a human while no operator is online.',
    )
    # Technical: operators were told once that the AI of this channel cannot
    # answer; cleared when the AI answers again (one alert per blocked period).
    ai_blocked_alert_sent = fields.Boolean(
        string='Operators Told the AI Cannot Answer', copy=False, readonly=True, groups=SYSTEM_GROUP,
        help='The operators were alerted once that the AI of this channel cannot answer; cleared when it answers '
             'again.')
    ai_blocked_alert_at = fields.Datetime(
        string='Last Cannot-Answer Alert', copy=False, readonly=True, groups=SYSTEM_GROUP,
        help='When the operators were last alerted that the AI of this channel cannot answer: at most one such '
             'alert in 10 minutes.')
    ai_full_alert_sent = fields.Boolean(
        string='Operators Told the Reply Queue Is Full', copy=False, readonly=True, groups=SYSTEM_GROUP,
        help='The operators were alerted once that the caps of unfinished replies refuse visitor messages of this '
             'channel; cleared when a reply is queued again.')
    ai_full_alert_at = fields.Datetime(
        string='Last Reply-Queue-Full Alert', copy=False, readonly=True, groups=SYSTEM_GROUP,
        help='When the operators were last alerted that the caps of unfinished replies refuse visitor messages of '
             'this channel: at most one such alert in 10 minutes.')

    # --- Status (read with administrator rights; fixed sentences only) ---

    @api.depends('ai_enabled', 'ai_assistant_id')
    @api.depends_context('uid')
    def _compute_ai_state(self):
        for channel in self:
            record = channel.sudo()
            assistant = record.ai_assistant_id
            problems = channel._ai_problems()
            if not record.ai_enabled:
                channel.ai_state = STATE_OFF
            else:
                channel.ai_state = STATE_BLOCKED if problems else STATE_OK
            channel.ai_state_reason = '\n'.join(problems) if problems else False
            channel.ai_customer_safe_warning = bool(assistant) and not assistant.connection_id.customer_safe

    def _ai_assistant(self):
        """The channel's AI assistant (sudo), or an empty recordset."""
        self.ensure_one()
        return self.sudo().ai_assistant_id

    def _ai_connection_record(self):
        """The AI connection of the channel's assistant (sudo), or an empty recordset."""
        self.ensure_one()
        return self._ai_assistant().connection_id

    def _ai_problems(self):
        """Fixed sentences why the AI of this channel cannot answer now (empty:
        it can). Never a URL, a key or a connection name."""
        self.ensure_one()
        assistant = self._ai_assistant()
        if not assistant:
            return [self.env._('No AI assistant is chosen yet.')]
        return assistant._problems()

    # --- Connection (read through sudo; callers never expose the key) ---

    def _ai_connection(self):
        """(backend type, endpoint URL, key) of the channel's AI assistant.

        LiteLLM URLs are normalized: no trailing slash, no /chat/completions.
        Without an assistant or a connection: ('openai', '', '')."""
        self.ensure_one()
        connection = self._ai_connection_record()
        if not connection:
            return BACKEND_OPENAI, '', ''
        return connection.backend_type or BACKEND_OPENAI, connection._runtime_url(), connection._get_api_key()

    def _ai_connection_is_ready(self):
        """True when the channel's AI assistant can answer: the assistant is
        active and available in Live Chat, its connection is active and ready,
        and the URL is allowed."""
        self.ensure_one()
        return not self._ai_problems()

    # --- Constraints ---

    @api.constrains('ai_handoff_pause_minutes')
    def _check_ai_handoff_pause_minutes(self):
        for record in self:
            minutes = record.ai_handoff_pause_minutes
            if minutes < 1 or minutes > MAX_HANDOFF_PAUSE_MINUTES:
                raise ValidationError(self.env._('The pause after a human reply must be between 1 and 1440 '
                                                 'minutes.'))

    @api.constrains('ai_handoff_wait_minutes')
    def _check_ai_handoff_wait_minutes(self):
        for record in self:
            minutes = record.ai_handoff_wait_minutes
            if minutes < 1 or minutes > MAX_HANDOFF_PAUSE_MINUTES:
                raise ValidationError(self.env._('The wait for a human must be between 1 and 1440 minutes.'))

    @api.constrains('ai_assistant_id')
    def _check_ai_assistant(self):
        # sudo: managers cannot read whether an assistant is available in Live Chat
        for channel in self.sudo():
            assistant = channel.ai_assistant_id
            if assistant and not assistant.active:
                raise ValidationError(self.env._(
                    'This AI assistant is archived. Ask a system administrator to restore it, or choose '
                    'another AI assistant.'))
            if assistant and not assistant.livechat_available:
                raise ValidationError(self.env._(
                    'This AI assistant is not available in Live Chat. Ask a system administrator to tick '
                    '"Available in Live Chat" on it, or choose another AI assistant.'))

    # Re-checked when AI is enabled (values stored before these checks
    # existed, e.g. by an earlier version, must not reach the backend).
    _AI_RANGE_CHECKS = (
        '_check_ai_handoff_pause_minutes',
        '_check_ai_handoff_wait_minutes',
    )

    def _ai_check_all_ranges(self):
        for method in self._AI_RANGE_CHECKS:
            getattr(self, method)()

    def _ai_check_enable_requirements(self):
        """An AI-enabled channel needs an AI assistant that can answer.

        Runs as the saving user (e.g. a Live Chat manager); the assistant and
        its connection are only probed through sudo: no value reaches the
        error message."""
        for channel in self.sudo():
            if channel.ai_enabled and channel._ai_problems():
                raise UserError(self.env._(
                    'The Live Chat channel "%(name)s" has no AI assistant that can answer yet. A system '
                    'administrator creates the AI assistant and its AI connection in Live Chat > Configuration '
                    '> AI Assistants; then choose it here.', name=channel.name))

    # --- CRUD ---

    @api.model
    def _check_ai_config_access(self, vals):
        """Only Live Chat managers configure the AI of a channel. Field groups
        already stop reads and writes of the ai_* fields, but Odoo does not
        check field groups on create, so create (and write) check here."""
        if self.env.su:
            return
        names = {name for name in vals if name.startswith('ai_') and name in self._fields}
        if names and not self.env.user.has_group(AI_CONFIG_GROUP):
            raise AccessError(self.env._('Only Live Chat managers can set up the AI of a channel.'))
        if names & set(ALERT_FIELDS) and not self.env.user.has_group(SYSTEM_GROUP):
            raise AccessError(self.env._('Only Live Chat managers can set up the AI of a channel.'))

    @api.model
    def _ai_explicit_values(self):
        """Every stored ai_* field of a channel with its own default (or
        empty): create() is given them explicitly for a caller who may not set
        up the AI, so neither default_* context keys nor the caller's own
        ir.default rows can set one."""
        values = {}
        for name, field in self._fields.items():
            if name.startswith('ai_') and field.store and not field.compute and not field.related:
                values[name] = field.default(self) if field.default else False
        return values

    @api.model
    def _check_ai_manager(self):
        if not self.env.is_superuser() and not self.env.user.has_group(AI_CONFIG_GROUP):
            raise AccessError(self.env._('Only Live Chat managers can use this feature.'))

    @api.model
    def _check_system_admin(self):
        if not self.env.su and not (self.env.uid and self.env.user.has_group(SYSTEM_GROUP)):
            raise AccessError(self.env._('Only system administrators can manage AI connections and AI '
                                         'assistants.'))

    @api.model_create_multi
    def create(self, vals_list):
        # The default_<field> keys of the context become values inside super().create() (default_get),
        # where Odoo checks no field group: they count as values here.
        defaults = {key[len('default_'):]: value for key, value in self.env.context.items()
                    if key.startswith('default_ai_')}
        for vals in vals_list:
            self._check_ai_config_access({**defaults, **vals})
        if self.env.uid != SUPERUSER_ID and not self.env.user.has_group(AI_CONFIG_GROUP):
            # default_get also reads the caller's own ir.default rows (any employee may write them): a caller
            # who may not set up the AI gets every ai_* field explicitly (sudo() keeps the uid, so also there)
            explicit = self._ai_explicit_values()
            vals_list = [{**explicit, **vals} for vals in vals_list]
        channels = super().create(vals_list)
        # sudo: an operator may create a channel (AI off); the ai_* fields are manager-only.
        channels.sudo().filtered('ai_enabled')._ai_check_enable_requirements()
        return channels

    def write(self, vals):
        self._check_ai_config_access(vals)
        current = self.sudo()
        enabling = current.filtered(lambda c: not c.ai_enabled) if vals.get('ai_enabled') else current.browse()
        changed_assistant = current.browse()
        if 'ai_assistant_id' in vals:
            new = self.env['im_livechat.ai.assistant'].sudo().browse(vals['ai_assistant_id'] or [])
            changed_assistant = current.filtered(
                lambda c: c.ai_assistant_id.connection_id != new.connection_id)
        res = super().write(vals)
        if enabling:
            # Enabling AI re-validates every AI setting.
            enabling._ai_check_all_ranges()
        if {'ai_enabled', 'ai_assistant_id'} & set(vals):
            current._ai_check_enable_requirements()
        if changed_assistant:
            # the 18.0.1.x key copy of a channel belongs to its old connection (rollback)
            self.env['im_livechat.ai.connection']._drop_legacy_channel_keys(channel_ids=changed_assistant.ids)
        return res

    def copy_data(self, default=None):
        """A copy starts with AI off; it keeps an AI assistant that is still
        selectable and drops an archived one."""
        vals_list = super().copy_data(default=default)
        for channel, vals in zip(self, vals_list):
            if not (default or {}).get('ai_enabled'):
                vals['ai_enabled'] = False
            assistant = channel.sudo().ai_assistant_id
            if 'ai_assistant_id' not in (default or {}) and assistant and not (
                    assistant.active and assistant.livechat_available):
                vals['ai_assistant_id'] = False
        return vals_list

    # --- Live chat window (AI disclosure) ---

    def _get_channel_infos(self):
        """Visitors of an AI-enabled channel see the AI welcome message
        (rendered by the widget as the first message of the chat)."""
        infos = super()._get_channel_infos()
        channel = self.sudo()
        if channel.ai_enabled:
            infos['default_message'] = self._ai_text(channel.ai_welcome_message, DEFAULT_WELCOME_MESSAGE,
                                                     lang=self.env.lang)
        return infos

    # --- No operator online (18.0.2.4.0) ---

    def _ai_serves_offline(self):
        """True when the AI receives visitors although no operator is online:
        the AI is on, "Answer When No Operator Is Online" is ticked and the
        assistant can answer. A channel whose AI cannot answer stays hidden."""
        self.ensure_one()
        channel = self.sudo()
        return bool(channel.ai_enabled and channel.ai_answer_offline and not channel.available_operator_ids
                    and channel._ai_offline_operator() and channel._ai_connection_is_ready())

    def _ai_offline_operator(self, previous_operator_id=None, visitor_user_id=None):
        """The operator a conversation is assigned to while none is online: the
        previous one when still an operator of the channel, else the first one
        (an internal user). The conversation is in their Discuss when they are
        back. Without any operator the channel cannot open a conversation.
        An operator who tries the website chat is not assigned to themselves
        when there is another one."""
        self.ensure_one()
        operators = self.sudo().user_ids.filtered(lambda user: user.active and not user.share).sorted('id')
        previous = operators.filtered(lambda user: user.partner_id.id == previous_operator_id)
        others = operators.filtered(lambda user: user.id != visitor_user_id)
        return (previous or others or operators)[:1]

    def _get_livechat_discuss_channel_vals(self, anonymous_name, previous_operator_id=None, chatbot_script=None,
                                           user_id=None, country_id=None, lang=None):
        """A new conversation without a chatbot may be opened while no operator
        is online (see _get_operator)."""
        channel = self if chatbot_script else self.with_context(
            im_livechat_ai_offline=True, im_livechat_ai_visitor_user=user_id)
        return super(ImLivechatChannel, channel)._get_livechat_discuss_channel_vals(
            anonymous_name, previous_operator_id=previous_operator_id, chatbot_script=chatbot_script,
            user_id=user_id, country_id=country_id, lang=lang)

    def _get_operator(self, previous_operator_id=None, lang=None, country_id=None):
        """Only for a new conversation: a chatbot script that looks for an
        operator must still find nobody, so its own steps go on."""
        operator = super()._get_operator(previous_operator_id=previous_operator_id, lang=lang, country_id=country_id)
        if not operator and self.env.context.get('im_livechat_ai_offline') and self._ai_serves_offline():
            return self._ai_offline_operator(
                previous_operator_id, visitor_user_id=self.env.context.get('im_livechat_ai_visitor_user'))
        return operator

    def get_livechat_info(self, username=None):
        """The chat widget is loaded although no operator is online."""
        info = super().get_livechat_info(username=username)
        if not info['available'] and self._ai_serves_offline():
            info['available'] = True
            info['options'] = self._get_channel_infos()
            info['options']['default_username'] = username if username is not None else self.env._('Visitor')
        return info

    # --- Bot partners ---

    def _get_bot_partner(self):
        """Author of AI messages, read-only: the assistant's bot partner, or the
        module's default bot partner when the channel has none."""
        self.ensure_one()
        partner = self._ai_assistant().partner_id
        if partner:
            return partner
        return self.env.ref(DEFAULT_BOT_XMLID)

    @api.model
    def _ai_bot_partner_ids(self, channel=None):
        """Partners that are the AI itself: the bot partner of every AI
        assistant (archived ones included), every partner tagged 「AI
        機器人」 without a user (former 18.0.1.x channel bots), and the
        module's default bot. ``channel`` is kept for compatibility."""
        ids = set(self.env['im_livechat.ai.assistant'].sudo().with_context(active_test=False).search(
            [('partner_id', '!=', False)]).partner_id.ids)
        category = self.env.ref('im_livechat_ai.partner_category_ai_bot', raise_if_not_found=False)
        if category:
            ids.update(self.env['res.partner'].sudo().with_context(active_test=False).search(
                [('category_id', 'in', category.ids), ('user_ids', '=', False)]).ids)
        default_bot = self.env.ref(DEFAULT_BOT_XMLID, raise_if_not_found=False)
        if default_bot:
            ids.add(default_bot.id)
        return ids

    @api.model
    def _ai_bot_avatar(self):
        """Base64 avatar of the AI bot partners (shipped with the module)."""
        return bot_avatar()

    # --- Human handoff ---

    def _ai_handoff_keyword_list(self):
        """Keywords, lower case, inner whitespace collapsed to one space."""
        self.ensure_one()
        raw = self.sudo().ai_handoff_keywords or ''
        if not raw.strip() and self._ai_connection_record().backend_type == BACKEND_BOT_API:
            raw = HANDOFF_KEYWORDS_1_1_0  # Odoo does not ask the bot to decide the handoff
        return [' '.join(k.lower().split()) for k in re.split(r'[,，、\n]', raw) if k.strip()]

    def _ai_is_handoff_request(self, text):
        """True when the visitor text contains one of the handoff keywords:
        Chinese (any non-Latin) entries anywhere in the text, English words
        and phrases as whole words, case-insensitive, any whitespace between
        the words."""
        self.ensure_one()
        text = (text or '').lower()
        if not text:
            return False
        for keyword in self._ai_handoff_keyword_list():
            if _WORD_CHARS_RE.match(keyword):
                phrase = r'\s+'.join(re.escape(word) for word in keyword.split(' '))
                pattern = r'(?<![0-9a-z_])' + phrase + r'(?![0-9a-z_])'
                if re.search(pattern, text):
                    return True
            elif keyword in text:
                return True
        return False

    def _ai_pause_minutes(self):
        """Pause after an operator's message (minutes)."""
        self.ensure_one()
        minutes = self.sudo().ai_handoff_pause_minutes or DEFAULT_HANDOFF_PAUSE_MINUTES
        return max(1, min(minutes, MAX_HANDOFF_PAUSE_MINUTES))

    def _ai_wait_minutes(self):
        """Wait for an operator after a visitor's handoff request (minutes)."""
        self.ensure_one()
        minutes = self.sudo().ai_handoff_wait_minutes or DEFAULT_HANDOFF_WAIT_MINUTES
        return max(1, min(minutes, MAX_HANDOFF_PAUSE_MINUTES))

    def _ai_lang_env(self, lang=None):
        """Environment translating into `lang` (an installed language, else the current one)."""
        return self.with_context(lang=self.env['im_livechat.ai.assistant']._installed_lang(lang)).env

    def _ai_text(self, stored, default, lang=None):
        """A visitor text of the channel in the visitor's language: a text the
        administrator wrote is sent as written; an empty field and a default
        text nobody changed (English, or its translation in an installed
        language) are the default in `lang`. Without `lang` (the visitor's
        language is unknown) the text is sent as stored; an empty field and
        the untouched English default are the default in the site's language."""
        if not lang:
            if (stored or '').strip() not in ('', default):
                return stored
            lang = self.env['im_livechat.ai.assistant']._site_lang()
        env = self._ai_lang_env(lang)
        if (stored or '').strip():
            langs = [code for code, _name in self.env['res.lang'].get_installed()]
            defaults = {default} | {self.with_context(lang=code).env._(default) for code in langs}
            if stored.strip() not in defaults:
                return stored
        return env._(default)

    @api.model
    def _ai_localize_default_texts(self):
        """Put the default texts nobody changed in the site's language, so an
        administrator reads what the visitors get. A default is computed while
        the module is installed, when the language is English."""
        env = self.with_context(lang=self.env['im_livechat.ai.assistant']._site_lang()).env
        changed = 0
        for channel in self.sudo().with_context(active_test=False).search([]):
            vals = {name: env._(default) for name, default in DEFAULT_TEXTS.items()
                    if (channel[name] or '').strip() == default and env._(default) != default}
            if vals:
                channel.write(vals)
                changed += 1
        return changed

    def _ai_handoff_message_text(self, lang=None):
        self.ensure_one()
        return self._ai_text(self.sudo().ai_handoff_message, DEFAULT_HANDOFF_MESSAGE, lang)

    def _ai_offline_handoff_message_text(self, lang=None):
        self.ensure_one()
        return self._ai_text(self.sudo().ai_offline_handoff_message, DEFAULT_OFFLINE_HANDOFF_MESSAGE, lang)

    def _ai_pause_notice_text(self, lang=None):
        """The waiting notice with %(minutes)s replaced by the wait minutes.

        Plain replacement, not %-formatting: an administrator's text with
        other % signs or placeholders is sent as written and never raises.
        The bot message escapes the text when it is posted.
        """
        self.ensure_one()
        text = self._ai_text(self.sudo().ai_pause_notice, DEFAULT_PAUSE_NOTICE, lang)
        return _PAUSE_NOTICE_PLACEHOLDER_RE.sub(str(self._ai_wait_minutes()), text)

    def _ai_error_text(self, lang=None):
        """The text the visitor gets when the AI cannot answer (the assistant's error message)."""
        self.ensure_one()
        return self._ai_assistant()._error_text(lang or self.env['im_livechat.ai.assistant']._site_lang())

    # --- Runtime bounds (legacy or hand-edited values never reach the backend) ---

    def _ai_max_history_value(self):
        self.ensure_one()
        assistant = self._ai_assistant()
        return max(1, min(assistant.max_history or 50, 200))

    def _ai_document_mode(self):
        self.ensure_one()
        return self._ai_connection_record().document_mode or 'file'

    def _ai_request_timeout_value(self):
        """Seconds one answer may take (the connection's timeout, 10-300),
        retries included."""
        self.ensure_one()
        connection = self._ai_connection_record()
        if not connection:
            return LLM_REQUEST_TIMEOUT
        return connection._timeout_value()

    # --- Response Processing ---

    @staticmethod
    def _strip_think_tags(text):
        """Remove <think>/<thinking> reasoning blocks (also unclosed) and
        special tokens such as <|eot_id|> from a backend answer."""
        return strip_think(text)

    # --- Queueing ---

    def _trigger_ai_response(self, discuss_channel, message, kind='reply', run_after=None):
        """
        Queue an AI reply (or a human handoff notice) for a visitor message.

        Creates an im_livechat.ai.job in the current (visitor) transaction;
        the job is processed after commit by a background thread, or by the
        recovery cron if that thread is lost. When the channel's AI cannot
        answer (no usable assistant), no reply job is created: the
        conversation gets one fixed notice per blocked period and the
        operators one alert per blocked period of the channel.

        Args:
            discuss_channel (discuss.channel): The livechat session
            message (mail.message): The visitor's message
            kind (str): 'reply' (backend answer), 'handoff' (fixed notice and
                operator alert, no backend call) or 'notice' (waiting
                notice, no backend call)
            run_after (datetime|None): deferred reply: answer at this time
                (end of a handoff wait), run by the recovery cron

        Returns:
            im_livechat.ai.job: the queued job, or an empty recordset
        """
        self.ensure_one()
        Job = self.env['im_livechat.ai.job']
        channel = self.sudo()

        if not channel.ai_enabled:
            return Job

        if kind in ('handoff', 'notice'):
            return Job._create_for_message(discuss_channel, message, kind=kind)

        if not self._ai_connection_is_ready():
            self._ai_handle_blocked(discuss_channel, message)
            return Job

        job = Job._create_for_message(discuss_channel, message, run_after=run_after)
        if job:
            # answering again: a later blocked period gets its notice and its alert
            session = discuss_channel.sudo()
            if session.ai_blocked_notice_sent:
                session.ai_blocked_notice_sent = False
            for flag, _at in ALERT_KINDS.values():
                if channel[flag]:
                    channel[flag] = False
        elif not run_after:
            # the cap of unfinished reply jobs refused it (channel or database)
            self._ai_handle_full(discuss_channel, message)
        return job

    def _ai_handle_blocked(self, discuss_channel, message):
        """The channel's AI is on but cannot answer: no job, no backend call.
        The server log gets a warning (at most once per channel and process in
        BLOCKED_WARNING_SECONDS), the conversation one notification per
        blocked period (never read as history, never answered) and the
        operators one alert per blocked period of the channel, at most one in
        ALERT_WINDOW_MINUTES (see _ai_alert_once)."""
        self.ensure_one()
        now = time.monotonic()
        last = _BLOCKED_WARNED.get(self.id)
        if last is None or now - last >= BLOCKED_WARNING_SECONDS:
            _BLOCKED_WARNED[self.id] = now
            _logger.warning("Live chat channel %s: the AI is on but cannot answer (no usable AI assistant or "
                            "AI connection); no reply job queued", self.id)
        session = discuss_channel.sudo()
        if not session.ai_blocked_notice_sent:
            session._ai_post_blocked_notice(self)
        self._ai_alert_once('blocked', lambda: self.env['im_livechat.ai.job']._notify_blocked(self, session))

    def _ai_handle_full(self, discuss_channel, message):
        """The cap of unfinished reply jobs (of the channel, or of the
        database) refused the job: as for a blocked channel, the conversation
        gets one notice per period, the operators one alert per period of the
        channel and at most one in ALERT_WINDOW_MINUTES (a cap that refills at
        every freed slot ends a period with each queued reply), the server log
        a warning at most once per channel and process in
        BLOCKED_WARNING_SECONDS. The next queued reply ends the period."""
        self.ensure_one()
        now = time.monotonic()
        last = _FULL_WARNED.get(self.id)
        if last is None or now - last >= BLOCKED_WARNING_SECONDS:
            _FULL_WARNED[self.id] = now
            _logger.warning("Live chat channel %s: too many unfinished AI reply jobs; no reply job queued", self.id)
        session = discuss_channel.sudo()
        if not session.ai_blocked_notice_sent:
            session._ai_post_blocked_notice(self)
        self._ai_alert_once('full', lambda: self.env['im_livechat.ai.job']._notify_full(self, session))

    def _ai_alert_once(self, kind, notify):
        """Run ``notify`` (the operator alert of a blocked or a full channel,
        ``kind`` 'blocked' or 'full') once per period of the channel (its flag,
        cleared when a reply is queued again) and at most once in
        ALERT_WINDOW_MINUTES (its time): see _ai_claim_alert. ``notify``
        returns whether anybody was told; when nobody was, the claim is undone
        and the next refused message tries again."""
        self.ensure_one()
        try:
            with self.env.cr.savepoint():
                if self._ai_claim_alert(kind) and not notify():
                    raise _NobodyAlerted()
        except _NobodyAlerted:
            pass
        except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
            raise
        except Exception as e:  # noqa: BLE001 - the visitor's message stays; the next one tries again
            _logger.error("Live chat channel %s: could not alert the operators that the AI cannot answer: %s",
                          self.id, exception_frames(e))

    def _ai_claim_alert(self, kind):
        """Claim the cannot-answer alert ``kind`` of the channel with one UPDATE
        of its row: a visitor request (REPEATABLE READ) and the job threads
        (READ COMMITTED) never both alert. The row is taken FOR NO KEY UPDATE
        SKIP LOCKED: another claim or a write of the channel skips this one
        (the alert is that one's, or the next refused message's), while the
        KEY SHARE locks of inserts that reference the channel (sessions, jobs,
        call logs, usage) neither wait for it nor make it skip. Returns whether
        this caller alerts."""
        self.ensure_one()
        flag, at = ALERT_KINDS[kind]
        channel = self.sudo()
        channel.flush_recordset(list(ALERT_FIELDS))
        now = fields.Datetime.now()
        self.env.cr.execute(SQL(
            """UPDATE im_livechat_channel SET %(flag)s = TRUE, %(at)s = %(now)s
                WHERE id = (SELECT id FROM im_livechat_channel
                             WHERE id = %(id)s AND %(flag)s IS NOT TRUE AND (%(at)s IS NULL OR %(at)s <= %(since)s)
                             FOR NO KEY UPDATE SKIP LOCKED)""",
            flag=SQL.identifier(flag), at=SQL.identifier(at), now=now, id=self.id,
            since=now - timedelta(minutes=ALERT_WINDOW_MINUTES)))
        claimed = bool(self.env.cr.rowcount)
        channel.invalidate_recordset(list(ALERT_FIELDS))
        return claimed

    # --- Backend requests ---

    @api.model
    def _ai_session_id(self, discuss_channel):
        """Stable id of one conversation: ``woow-ai-<db uuid 8 hex>-<discuss.channel id>``
        (aligned with Discuss AI, so n8n memory keyed on it continues)."""
        uuid = self.env['ir.config_parameter'].sudo().get_param('database.uuid') or ''
        return 'woow-ai-%s-%s' % (uuid.replace('-', '')[:8], discuss_channel.id)

    def _ai_surface_info(self):
        """``surface`` of the n8n body (and ``surface_*`` LiteLLM metadata)."""
        self.ensure_one()
        return {'type': 'livechat', 'livechat_channel_id': self.id}

    @api.model
    def _ai_openai_metadata(self, session_id, identity, livechat_channel_name, surface=None):
        """LiteLLM ``metadata``: string keys and values (at most 16 keys of at
        most 512 characters; informational, LiteLLM does not pass it to the
        model): ``session_id``, the surface as ``surface_<key>``, the visitor
        as ``odoo_<key>`` (never the email), then ``livechat_channel``."""
        metadata = {'session_id': session_id}
        for key, value in (surface or {}).items():
            if value in (None, '') or isinstance(value, (dict, list, tuple)):
                continue
            if isinstance(value, bool):
                value = 'true' if value else 'false'
            metadata['surface_%s' % key] = str(value)[:METADATA_MAX_VALUE]
        for key in ('partner_id', 'guest_id', 'name', 'lang', 'is_portal', 'is_guest'):
            value = identity.get(key)
            if key == 'name':
                value = one_line_name(value)  # one line; a name with an '@' counts as no name (contract 3.14)
            if value in (None, '', False) and not isinstance(value, bool):
                continue
            if isinstance(value, bool):
                value = 'true' if value else 'false'
            metadata['odoo_%s' % key] = str(value)[:METADATA_MAX_VALUE]
        if livechat_channel_name:
            metadata['livechat_channel'] = livechat_channel_name[:METADATA_MAX_VALUE]
        return dict(list(metadata.items())[:METADATA_MAX_KEYS])

    def _ai_build_request(self, discuss_channel, conversation, trigger_message=None, plan=None, drop=frozenset()):
        """The HTTP request of one reply (reads the database; no HTTP).

        The current time (contract 3.6, 3.7) is computed once here: the n8n
        ``now``, or the time line of the LiteLLM system message.

        A request of the file fallback (contract 3.7) is built again the same
        way, its current time too, with ``plan``: the attachment plan of the
        turn's first request (the same choice of files), and ``drop``: the
        history positions whose file parts it leaves out.

        Returns:
            dict: backend, url, headers, payload (the JSON body as a dict),
                body (bytes), token (n8n signing secret, in memory only),
                timeout (seconds of the whole answer); LiteLLM also prepared
                (see _ai_openai_prepare), dropped (``drop``) and left_out (the
                ids of the attachments whose file parts it leaves out)
        Raises:
            LLMNotConfigured: no usable assistant / connection, or the URL not allowed
        """
        self.ensure_one()
        channel = self.sudo()
        assistant = channel.ai_assistant_id
        connection = assistant.connection_id
        if not assistant or not connection:
            raise LLMNotConfigured('no AI assistant or AI connection')
        backend, url, token = channel._ai_connection()
        if not url or (backend in (BACKEND_OPENAI, BACKEND_BOT_API) and not token):
            raise LLMNotConfigured('endpoint URL or API key missing')
        if not endpoint_url_allowed(url):
            raise LLMNotConfigured('endpoint URL not allowed (https only, http for local hosts)')
        session = discuss_channel.sudo()
        session_id = self._ai_session_id(session)
        identity = session._ai_visitor_identity()
        now = session._ai_current_time(identity)
        headers = {'Content-Type': 'application/json'}
        timeout = connection._timeout_value()
        if backend == BACKEND_N8N:
            payload = channel._ai_n8n_payload(session, conversation, session_id, identity, trigger_message, now=now)
            return {
                'backend': backend, 'url': url, 'headers': headers, 'payload': payload,
                'body': json_dumps(payload).encode(), 'token': token, 'timeout': timeout,
            }
        if backend == BACKEND_BOT_API:
            bot = channel._ai_bot_api_turn(session, connection, url, conversation, session_id, trigger_message)
            # payload: what the call log shows; the exchange replaces it by the last body it sent
            payload = {'message': bot['texts']['known' if bot['state']['thread'] else 'new']}
            if bot['state']['thread']:
                payload['thread'] = bot['state']['thread']
            return {'backend': backend, 'url': url, 'headers': headers, 'payload': payload, 'body': None,
                    'token': token, 'timeout': timeout, 'bot': bot}
        payload = {}
        model = (connection.model or '').strip()
        if model:
            payload['model'] = model
        prepared = session._ai_openai_prepare(conversation, livechat_channel=channel, now=now, plan=plan)
        payload['messages'] = session._ai_openai_render(prepared, drop=drop)
        payload['user'] = session_id
        payload['metadata'] = self._ai_openai_metadata(session_id, identity, channel.name or '',
                                                       surface=channel._ai_surface_info())
        headers['Authorization'] = 'Bearer %s' % token
        parts = plan_file_parts(prepared['plan'])
        return {
            'backend': backend, 'url': url + '/chat/completions', 'headers': headers,
            'payload': payload, 'body': json_dumps(payload).encode(), 'token': None, 'timeout': timeout,
            'prepared': prepared, 'dropped': frozenset(drop),
            'left_out': sorted(attachment_id for position in drop for attachment_id in parts.get(position, ())),
        }

    @staticmethod
    def _ai_file_fallback_drop(request, error, deadline):
        """What the next request of the file fallback leaves out (contract 3.7), or None when there is none.

        A LiteLLM request that carries file parts (inline images, or documents
        in 'file' mode) and that the backend refused with HTTP 400, 413, 415,
        422 or 500 is sent again at once, without a wait, not counted in the
        connection's retries, and never with less than
        FILE_FALLBACK_MIN_SECONDS left before the answer's deadline: first
        without the file parts of the earlier visitor messages; then, when that
        is refused the same way and file parts are left (the newest visitor
        message's), without any file part. A file left out is its ``[附件]``
        line and the note ``[附件說明] <name>：模型無法讀取這個檔案，只附下載連結。``.
        A request without file parts, any other answer or n8n: None.

        Returns:
            frozenset|None: the history positions whose file parts the next
                request leaves out (those of the refused request included)
        """
        prepared = request.get('prepared')
        if not prepared or request['backend'] != BACKEND_OPENAI:
            return None
        response = getattr(error, 'response', None) if isinstance(error, requests.HTTPError) else None
        if response is None or response.status_code not in FILE_FALLBACK_STATUSES:
            return None
        if deadline - time.time() < FILE_FALLBACK_MIN_SECONDS:
            return None
        dropped = request.get('dropped') or frozenset()
        remaining = {position for position in plan_file_parts(prepared['plan']) if position not in dropped}
        if not remaining:
            return None  # this request carried no file part
        earlier = {position for position in remaining if position != prepared['current']}
        return frozenset(dropped | (earlier or remaining))

    def _ai_gate_open(self):
        """Contract 3.5, the run-time gate read again before a retry and before a request of the file fallback:
        an administrator may have changed the connection or the assistant, or a manager turned the AI off, while
        the previous request ran. True when the channel's AI is on and its assistant can answer."""
        self.ensure_one()
        self.env.invalidate_all()  # another transaction may have changed them: read them again
        channel = self.sudo()
        return bool(channel.ai_enabled) and channel._ai_connection_is_ready()

    def _ai_n8n_payload(self, session, conversation, session_id, identity, trigger_message=None, now=None):
        """n8n webhook body (docs/PROTOCOL.md): the contract keys, plus the
        fields an n8n Chat Trigger reads (``action``, ``sessionId``,
        ``chatInput``) and ``contact`` = this Live Chat channel (kept for the
        workflows written for 18.0.1.x; new workflows read ``assistant``).
        ``now``: the request's current time (default: session._ai_current_time)."""
        self.ensure_one()
        if now is None:
            now = session._ai_current_time(identity)
        assistant = self.sudo().ai_assistant_id
        history = conversation['history']
        current = None
        if trigger_message:
            current = next((e for e in history if e['message_id'] == trigger_message.id
                            and e['kind'] == 'visitor'), None)
        if current is None:
            current = next((e for e in reversed(history) if e['kind'] == 'visitor'), None)
        # Signed download URLs of the visitor attachments (nothing is inlined).
        base_url = session._ai_attachment_base_url()
        signed_at = time.time()

        def attachments(entry):
            return [session._ai_attachment_info(a, base_url=base_url, now=signed_at)
                    for a in entry.get('attachments') or []]

        message = {'id': None, 'text': '', 'attachments': []}
        if current:
            message = {'id': current['message_id'], 'text': current['text'], 'attachments': attachments(current)}
        return {
            'event': 'message',
            'session_id': session_id,
            # n8n Chat Trigger ("hosted chat") aliases
            'action': 'sendMessage',
            'sessionId': session_id,
            'chatInput': message['text'],
            'assistant': {'id': assistant.id, 'name': assistant.name or ''},
            'contact': {'id': self.id, 'name': self.name or ''},
            'user': identity,
            'channel': session._ai_channel_info(),
            'surface': self._ai_surface_info(),
            'system_prompt': conversation['system_prompt'] or '',
            'message': message,
            'history': [{'role': e['role'], 'text': e['text'], 'attachments': attachments(e)}
                        for e in history if e is not current],
            'events': [{
                'time': event['time'].strftime('%Y-%m-%dT%H:%M:%SZ'),  # contract 3.6: UTC, no fractions
                'kind': event['kind'],
                'text': event['text'],
            } for event in conversation['events']],
            'now': now,  # contract 3.6, 3.7: {utc, local, tz, weekday}
        }

    @staticmethod
    def _ai_post(request, timeout=None):
        """One HTTP POST (no database access) of the request's compact UTF-8
        JSON bytes (both backends). n8n bodies are signed per call (fresh
        timestamp) when a signing secret is set; redirects are never followed.
        ``timeout``: (connect, read) seconds."""
        headers = dict(request['headers'])
        n8n = request['backend'] == BACKEND_N8N
        if timeout is None:
            seconds = request.get('timeout') or (N8N_REQUEST_TIMEOUT if n8n else LLM_REQUEST_TIMEOUT)
            timeout = (min(CONNECT_TIMEOUT, seconds), seconds)
        body = request['body'] if request.get('body') is not None else json_dumps(request['payload']).encode()
        if n8n and request['token']:
            headers.update(n8n_signature_headers(request['token'], body))
        return requests.post(request['url'], data=body, headers=headers, timeout=timeout, allow_redirects=False)

    @staticmethod
    def _ai_parse_response(backend, response):
        """HTTP response -> (reply texts, skip, data). Raises on any error."""
        if response.status_code != 200:
            _logger.warning("AI backend answered HTTP %s", response.status_code)
            raise requests.HTTPError('HTTP %s' % response.status_code, response=response)
        try:
            data = response.json()
        except ValueError:
            raise LLMInvalidResponse('invalid response: not JSON')
        if backend == BACKEND_N8N:
            texts, skip = n8n_replies(data)
            return texts, skip, data
        text = openai_reply_text(data)
        if not text:
            raise LLMEmptyResponse('Empty response from LLM API')
        return [text], False, data

    @staticmethod
    def _ai_should_retry(backend, error):
        """Every backend: only a request that was not sent (the connection could
        not be opened) and HTTP 429 / 503 (the backend refused before working;
        a Bot API backend also HTTP 409: the bot is at its limit); never a read
        timeout, a reset after the request was sent or any other answer,
        because the backend may already be working on it. An error of a Bot
        API poll is never retried: the bot already has the message."""
        if getattr(error, 'no_retry', False):
            return False
        if isinstance(error, requests.HTTPError):
            response = error.response
            statuses = BOT_API_RETRY_STATUSES if backend == BACKEND_BOT_API else RETRY_STATUSES
            return response is not None and response.status_code in statuses
        return request_not_sent(error)

    # --- The Bot API backend (contract 3.15, tools/bot_api.py) ---

    def _ai_bot_api_turn(self, session, connection, url, conversation, session_id, trigger_message=None):
        """What one turn sends a woowtechbot / MausBot bot (reads the database; no HTTP).

        The bot keeps the conversation in its own thread, so the turn carries
        only what the bot was not given: the message being answered, and the
        earlier messages of the history it has not seen or whose answer was
        never posted (a visitor's message a newer one superseded, an
        operator's words under their label, a text the AI posted without this
        thread). OdooBot's messages are left out: they are notices for the
        operators (a LINE delivery failure, an alert), not part of what the
        visitor and the AI said.

        The context block holds Live Chat's event notes, never the assistant's
        system prompt, the handoff line or the time: all of them in a new
        thread; in a known thread only the ones that are new in this turn (the
        operator note when an operator's message is among the earlier messages
        sent now, the note of a request for a human while nobody was online
        until an answer to a later message was posted, the note of a handoff
        wait that ended).

        Returns:
            dict: texts ({'known': the message for the stored thread, 'new':
                the same turn as the first message of a new thread}), state
                (see bot_api_exchange: the stored thread, or None), key (what a
                thread of this connection belongs to), message_id (the id of
                the message being answered)
        """
        self.ensure_one()
        key = bot_thread_key(connection.id, url)
        stored = session._ai_bot_thread_state(key)
        history = conversation['history']
        current = None
        if trigger_message:
            current = next((position for position, entry in enumerate(history)
                            if entry['message_id'] == trigger_message.id and entry['kind'] == AUTHOR_VISITOR), None)
        if current is None:
            current = next((position for position in range(len(history) - 1, -1, -1)
                            if history[position]['kind'] == AUTHOR_VISITOR), None)
        before = history[:current or 0]
        odoobot = self.env.ref('base.partner_root', raise_if_not_found=False)
        notices = set()
        if odoobot and before:
            # sudo: mail.message - the authors of the history, read as the runtime reads the history itself
            notices = set(self.env['mail.message'].sudo().search([
                ('id', 'in', [entry['message_id'] for entry in before if entry['kind'] == AUTHOR_BOT]),
                ('author_id', '=', odoobot.id)]).ids)

        def files(entry):
            return [bot_file_line(' '.join((attachment.name or '').split()), attachment.mimetype,
                                  human_size(attachment.file_size))
                    for attachment in entry.get('attachments') or ()]

        def earlier(known):
            entries = []
            for entry in before:
                if entry['message_id'] in notices:
                    continue
                if known and (entry['message_id'] <= known['message'] or entry['message_id'] in known['replies']):
                    continue  # given to the bot in a turn whose answer was posted, or written by the bot
                entries.append({'role': 'assistant' if entry['kind'] == AUTHOR_BOT else 'user',
                                'text': entry['text'], 'labelled': entry['kind'] == AUTHOR_OPERATOR,
                                'files': files(entry)})
            return entries

        entry = history[current] if current is not None else {'text': '', 'message_id': False}
        message = {'text': entry['text'], 'files': files(entry)}
        events = conversation['events']
        texts = {'new': bot_api_message(session_id, [event['text'] for event in events], earlier(None), message, True)}
        if stored:
            sent_now = earlier(stored)

            def is_new(event):
                if event['kind'] == 'operator':
                    return any(item['labelled'] for item in sent_now)
                return event['kind'] != 'offline_handoff' or event['message_id'] > stored['message']

            fresh = [event['text'] for event in events if is_new(event)]
            texts['known'] = bot_api_message(session_id, fresh, sent_now, message, False)
        else:
            texts['known'] = texts['new']
        return {
            'texts': texts,
            'state': {'thread': stored['thread'] if stored else None, 'accepted': False, 'forgotten': False},
            'key': key,
            'message_id': entry['message_id'],
        }

    def _ai_bot_api_answer(self, discuss_channel, request, deadline):
        """One exchange with the bot of a Bot API request (bot_api_exchange: the POST, its polls, a second POST
        after a busy thread, the turn again as a new thread). Whatever the outcome, the conversation's thread is
        written as the exchange left it, and the request's payload is the last body sent.

        Returns:
            tuple: (reply texts, the answer as the call log shows it)
        Raises:
            what bot_api_exchange raises; LLMInvalidResponse for an answer that is not one, LLMEmptyResponse
            for an answer without text
        """
        bot = request['bot']
        try:
            reply = bot_api_exchange(request['url'], request['token'], bot['texts'], bot['state'], deadline)
        except BotApiInvalid as e:
            raise LLMInvalidResponse(str(e))
        finally:
            request['payload'] = bot['state'].get('payload') or request['payload']
            discuss_channel._ai_bot_thread_store(bot)
        text = clean_answer(reply)
        if not text:
            raise LLMEmptyResponse('Empty response from the bot')
        return [text], {'reply': text, 'thread': bot['state'].get('thread')}

    def _generate_ai_reply(self, discuss_channel, conversation, before_call=None, trigger_message=None, job=None):
        """
        Produce one AI reply: one backend request with its bounded retries and
        one call log, plus at most two requests of the file fallback, each with
        its own call log.

        The connection's timeout bounds the whole answer, retries included:
        each call reads at most the time left, and a call is retried (at most
        the connection's retries, after 3 s then 10 s) only when it could not
        be sent or the backend answered HTTP 429 / 503, and only while the
        time left allows the wait.

        File fallback (contract 3.7, LiteLLM): a request with file parts that
        the backend refuses with HTTP 400, 413, 415, 422 or 500 (after those
        retries) is sent again at once without the file parts of the earlier
        visitor messages, then without any file part (see
        _ai_file_fallback_drop): no wait, within the same deadline, never
        started with less than a second left (checked again right before it is
        sent). Each fallback request is built again (its current time too) with
        the first request's choice of files, and has its own retries (the
        connection's Retries, waits from 3 s again). Each request writes its own
        call log; the answer is the first one that succeeds. When a fallback request succeeds, the
        result's ``left_out`` lists the files it left out: the job remembers
        them (im_livechat.ai.job.file_fallback_ids) before it posts, so later
        requests of the conversation send them as links from the start. When
        no request succeeds, ``left_out`` is empty: nothing is remembered.

        The run-time gate (contract 3.5) is checked again before each retry
        and each fallback request (_ai_gate_closed_before): when it blocks, no
        request is sent and the result is marked ``blocked``.

        Args:
            discuss_channel (discuss.channel): The chat session
            conversation (dict): result of discuss.channel._ai_conversation()
            before_call (callable|None): Called right before each HTTP call
                (the job commits there so no transaction stays open)
            trigger_message (mail.message|None): the visitor message being
                answered (n8n ``message``)
            job (im_livechat.ai.job|None): the job, for the call log

        Returns:
            dict: replies (list of str, [[handoff]] markers removed), reply
                (first reply or None), skip (bool, n8n), error (short text or
                None), calls (int), handoff (bool: the backend asked for a
                human), handoff_reason (str or None, n8n), usage ((prompt,
                completion) tokens), assistant / connection (the records the
                answer was asked from), left_out (ids of the attachments the
                successful request left out: the file fallback)
        """
        self.ensure_one()
        channel = self.sudo()
        assistant = channel.ai_assistant_id
        connection = assistant.connection_id
        result = {'replies': [], 'reply': None, 'skip': False, 'error': None, 'calls': 0,
                  'handoff': False, 'handoff_reason': None, 'usage': (0, 0),
                  'assistant': assistant, 'connection': connection, 'left_out': [], 'bot_thread': None}
        backend = connection.backend_type or BACKEND_OPENAI
        log_base = {
            'channel': channel, 'discuss_channel': discuss_channel, 'assistant': assistant,
            'connection': connection, 'job': job,
            'model_name': (connection.model or '').strip() if backend == BACKEND_OPENAI else False,
            'backend_type': backend,
        }
        started = time.time()
        try:
            request = channel._ai_build_request(discuss_channel, conversation, trigger_message)
            if request.get('bot'):
                # contract 3.15: what the job needs once the answer is posted (and to commit the thread at once)
                result['bot_thread'] = {'key': request['bot']['key'], 'message_id': request['bot']['message_id']}
        except LLMNotConfigured as e:
            result['error'] = self._short_llm_error(e)
            result['error_exc'] = e
            channel._create_api_log(status='error', error_message=type(e).__name__, duration=0, **log_base)
            return result

        retries = connection._max_retries_value()
        retried = 0  # retries of the current request (contract 3.3: the connection's Retries, per request)
        attempts = 0  # calls of the current request: its first call and its retries
        deadline = None
        refused = None  # (short error, exception) of the request a fallback request follows
        http_status = None
        while True:
            if before_call:
                before_call()  # after the last database read, right before the request
            if deadline is None:
                deadline = time.time() + request['timeout']
            elif attempts == 0 and deadline - time.time() < FILE_FALLBACK_MIN_SECONDS:
                # contract 3.7: a fallback request is not started with less than a second left, checked again after
                # the refused request's call log, the gate and the build; not sent, it leaves no call log
                result.update(error=refused[0], error_exc=refused[1])
                return result
            if attempts == 0:
                started = time.time()  # the call log of this request counts from here
            attempts += 1
            result['calls'] += 1
            left = max(1.0, deadline - time.time())
            http_status = None
            try:
                if backend == BACKEND_BOT_API:
                    # contract 3.15: the POSTs and polls of one turn are one request, within the deadline
                    texts, data = channel._ai_bot_api_answer(discuss_channel, request, deadline)
                    skip, http_status = False, request['bot']['state'].get('http_status') or 200
                else:
                    response = self._ai_post(request, timeout=(min(CONNECT_TIMEOUT, left), left))
                    http_status = getattr(response, 'status_code', None)
                    texts, skip, data = self._ai_parse_response(backend, response)
                prompt, completion, total = usage_tokens(data.get('usage') if isinstance(data, dict) else None)
                channel._create_api_log(
                    status='ok', request_payload=request['payload'], response_payload=data,
                    prompt_tokens=prompt, completion_tokens=completion, total_tokens=total,
                    duration=time.time() - started, retry_count=attempts - 1,
                    http_status=http_status, **log_base,
                )
                # Owner decision 40: the backend decides the handoff.
                handoff, reason = n8n_handoff(data) if backend == BACKEND_N8N else (False, None)
                texts, handoff = review_handoff(texts, handoff)
                if handoff:
                    skip = False  # with handoff, skip is ignored
                result.update(replies=texts, reply=texts[0] if texts else None, skip=skip,
                              handoff=handoff, handoff_reason=reason, usage=(prompt, completion),
                              left_out=list(request.get('left_out') or ()))
                return result
            except Exception as e:  # noqa: BLE001 - every failure is retried or reported
                if isinstance(e, requests.HTTPError) and e.response is not None:
                    http_status = e.response.status_code
                elif backend == BACKEND_BOT_API and http_status is None:
                    # an answer that was read but is not one (needs_approval, no reply text): its status
                    http_status = request['bot']['state'].get('http_status')
                # Full detail goes to the server log only (ids, status, type);
                # the stored log keeps the exception type name, never the
                # upstream body, a header or the key.
                last_error = self._short_llm_error(e)
                wait = LLM_RETRY_BACKOFF[min(retried, len(LLM_RETRY_BACKOFF) - 1)]
                can_retry = (retried < retries and self._ai_should_retry(backend, e)
                             and time.time() + wait < deadline)
                drop = None if can_retry else self._ai_file_fallback_drop(request, e, deadline)
                # An unexpected exception (a defect, a library change) also gets its code frames, never its
                # text (contract 3.9); the expected failures are described by their short text.
                expected = isinstance(e, (requests.HTTPError, requests.Timeout, requests.ConnectionError,
                                          LLMNotConfigured, LLMInvalidResponse, LLMEmptyResponse))
                _logger.warning(
                    "AI backend call failed for channel %s (call %s, %s): %s%s",
                    channel.id, result['calls'],
                    'retrying' if can_retry else ('sending it again without file parts' if drop else 'giving up'),
                    last_error, '' if expected else '\n' + exception_frames(e),
                )
                if can_retry:
                    retried += 1
                    if before_call:
                        before_call()  # no transaction stays open during the wait
                    time.sleep(wait)
                    if not channel._ai_gate_closed_before(result):
                        continue
                channel._create_api_log(
                    status=log_status(e), request_payload=request['payload'], error_message=type(e).__name__,
                    duration=time.time() - started, retry_count=attempts - 1, http_status=http_status,
                    **log_base,
                )
                if drop and not channel._ai_gate_closed_before(result):
                    fallback = channel._ai_file_fallback_request(discuss_channel, conversation, trigger_message,
                                                                request, drop)
                    if fallback:
                        # a new request: its own retries, the waits start again at 3 s
                        request, attempts, retried, refused = fallback, 0, 0, (last_error, e)
                        continue
                result.update(error=last_error, error_exc=e)
                return result

    def _ai_gate_closed_before(self, result):
        """Before a retry or a request of the file fallback: whether the run-time gate (contract 3.5, see
        _ai_gate_open) blocks it. Then no request is sent: ``result`` is marked ``blocked`` and keeps the error of
        the last request; the job finds the block in its checks before posting (skipped, with the notice)."""
        if self._ai_gate_open():
            return False
        _logger.info("Live chat channel %s: the AI cannot answer any more (checked before another request); no "
                     "request sent", self.id)
        result['blocked'] = True
        return True

    def _ai_file_fallback_request(self, discuss_channel, conversation, trigger_message, request, drop):
        """The request of the file fallback (contract 3.7) that leaves out the file parts of the history
        positions ``drop``: built again like the first one (its current time too), with the first request's
        choice of files (see _ai_build_request). None when it cannot be built: the turn then fails as before,
        and the server log gets the type name and code frames (contract 3.9)."""
        try:
            return self._ai_build_request(discuss_channel, conversation, trigger_message,
                                          plan=request['prepared']['plan'], drop=drop)
        except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
            raise
        except Exception as fallback_error:  # noqa: BLE001 - the answer fails as before
            _logger.warning("Live chat channel %s: the file fallback request could not be built: %s",
                            self.id, exception_frames(fallback_error))
            return None

    @api.model
    def _describe_llm_error(self, error):
        """Map an exception to (status_code or None, short operator-facing
        sentence). Never includes upstream response bodies, headers or the key."""
        _ = self.env._
        if isinstance(error, requests.HTTPError):
            status = error.response.status_code if error.response is not None else None
            messages = {
                400: _('the request or the model name is wrong'),
                401: _('the key or the signature is not valid'),
                403: _('the backend refused access'),
                404: _('the URL or the model does not exist'),
                408: _('the upstream service timed out'),
                413: _('the conversation is too long'),
                429: _('too many calls, or the quota is used up'),
            }
            if status in messages:
                return status, messages[status]
            if status and 300 <= status < 400:
                return status, _('the backend answered with a redirect (enter the final URL; redirects are '
                                 'not followed)')
            if status and status >= 500:
                return status, _('the AI backend or an upstream service is temporarily failing')
            return status, _('the backend answered with an error')
        if isinstance(error, requests.Timeout):
            return None, _('the backend did not answer in time')
        if isinstance(error, requests.ConnectionError):
            return None, _('could not connect to the AI backend')
        if isinstance(error, LLMNotConfigured):
            return None, _('the AI assistant or its AI connection is not set up')
        if isinstance(error, LLMInvalidResponse):
            return None, _('the answer has an invalid format')
        if isinstance(error, LLMEmptyResponse):
            return None, _('the AI answer is empty')
        return None, _('an unexpected error')

    @api.model
    def _short_llm_error(self, error):
        """Short error text for the job and the operator alert: ``HTTP <status>:``
        when there is one, a fixed sentence and the exception type name (no
        upstream body)."""
        status, message = self._describe_llm_error(error)
        prefix = f'HTTP {status}: ' if status else ''
        text = f'{prefix}{message} ({type(error).__name__})'
        return text[:MAX_LOG_ERROR_LENGTH]

    def _create_bot_message(self, env, discuss_channel, body, assistant=None):
        """
        Post a message to the livechat session as the AI bot.

        The text is rendered as markdown (tools/markdown.py: paragraphs,
        line breaks, **bold**, lists, tables, headings, code), every piece of
        it escaped first and the result sanitized, so an LLM answer can never
        inject HTML. Only links to the store's own hosts become clickable.

        Args:
            env (api.Environment): Environment with new cursor
            discuss_channel (discuss.channel): The chat session
            body (str): Message body text (markdown)
            assistant (im_livechat.ai.assistant|None): the assistant that wrote
                the answer (its bot partner is the author, also when a manager
                switched the channel's assistant while the backend answered);
                default: the channel's assistant

        Returns:
            mail.message: the posted message
        """
        self.ensure_one()

        bot_partner = assistant.sudo().partner_id if assistant and assistant.exists() else None
        if not bot_partner:
            bot_partner = self._get_bot_partner()
        safe_body = markdown_to_html(body, link_hosts=self._ai_link_hosts())

        return discuss_channel.with_context(mail_create_nosubscribe=True).message_post(
            body=safe_body,
            message_type='comment',
            subtype_xmlid='mail.mt_comment',
            author_id=bot_partner.id,
        )

    @staticmethod
    def _url_host(url):
        try:
            return (urlsplit(url).hostname or '').lower()
        except ValueError:
            return ''

    @api.model
    def _ai_link_hosts(self):
        """Hosts AI replies may link to: web.base.url and the domains of the
        websites (against prompt-injected phishing links)."""
        hosts = set()
        base_url = self.env['ir.config_parameter'].sudo().get_param('web.base.url') or ''
        candidates = [base_url]
        if 'website' in self.env:
            candidates += self.env['website'].sudo().search([]).mapped('domain')
        for value in candidates:
            value = (value or '').strip()
            if not value:
                continue
            if '://' not in value:
                value = 'https://' + value
            host = self._url_host(value)
            if host:
                hosts.add(host)
        return frozenset(hosts)

    def _create_api_log(self, status, channel=None, discuss_channel=None, assistant=None, connection=None,
                        job=None, model_name=None, backend_type=None, request_payload=None,
                        response_payload=None, prompt_tokens=0, completion_tokens=0, total_tokens=0,
                        duration=None, error_message=None, retry_count=0, http_status=None):
        """
        Create the call log of one request: the request with its retries, or a
        request of the file fallback (never fails the caller).

        Conversation content (request and response bodies) is only kept while
        the connection's "Log Request Content" is on (off by default). The key
        is never part of a payload, and the base64 data of inlined files is
        replaced by ``<N bytes base64 omitted>``. ``error_message`` is the
        exception type name only.
        """
        env = self.env
        try:
            vals = {
                'livechat_channel_id': (channel or self).id or False,
                'assistant_id': assistant.id if assistant else False,
                'connection_id': connection.id if connection else False,
                'job_id': job.id if job else False,
                'surface_type': 'livechat',
                'model': model_name or False,
                'backend_type': backend_type or False,
                'status': status,
                'http_status': http_status or False,
                'response_time': duration,
                'duration_ms': int((duration or 0) * 1000),
                'error_message': (error_message or '')[:MAX_LOG_ERROR_LENGTH] or False,
                'retry_count': retry_count,
                'prompt_tokens': prompt_tokens or 0,
                'completion_tokens': completion_tokens or 0,
                'total_tokens': total_tokens or 0,
            }
            if discuss_channel and env['discuss.channel'].browse(discuss_channel.id).exists():
                vals['discuss_channel_id'] = discuss_channel.id
            if connection and connection.sudo().log_payload:
                if request_payload:
                    vals['request_payload'] = json.dumps(redact_base64(request_payload), ensure_ascii=False,
                                                         default=str)[:MAX_LOG_PAYLOAD]
                if response_payload:
                    vals['response_payload'] = json.dumps(redact_base64(response_payload), ensure_ascii=False,
                                                          default=str)[:MAX_LOG_PAYLOAD]
            with env.cr.savepoint():
                # clean_context: no default_* key of a client context sets a field of the log
                return env['llm.api.log'].sudo().with_context(clean_context(env.context)).create(vals)
        except Exception as log_error:  # noqa: BLE001 - a log never breaks the reply
            _logger.error("Failed to create the AI call log: %s", type(log_error).__name__)
            return env['llm.api.log']

    # --- UI Action Methods ---

    def action_test_ai_connection(self):
        """Test the AI connection of this channel's assistant (system
        administrators only). See im_livechat.ai.connection._test_connection."""
        self.ensure_one()
        self._check_system_admin()
        assistant = self._ai_assistant()
        if not assistant or not assistant.connection_id:
            raise UserError(self.env._('Choose an AI assistant with an AI connection first.'))
        return assistant.connection_id._test_connection(assistant=assistant, channel=self.sudo())

    def action_view_api_logs(self):
        """Open the call logs of this channel (system administrators only)."""
        self.ensure_one()
        self._check_system_admin()
        action = self.env['ir.actions.act_window']._for_xml_id('im_livechat_ai.llm_api_log_action')
        action.update({
            'name': self.env._('Call Logs - %s', self.name),
            'domain': [('livechat_channel_id', '=', self.id)],
            'context': {'default_livechat_channel_id': self.id, 'search_default_filter_last_7_days': 1},
        })
        return action
