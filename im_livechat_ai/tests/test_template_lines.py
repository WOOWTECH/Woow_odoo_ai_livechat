# -*- coding: utf-8 -*-
"""Contract v1.4: template lines at the end of answers (CONTRACT.md 3.14, 3.6, 3.7; 18.0.2.2.0).

The staging bench (2026-11-28): a free model ended an answer with a line ``[Response]`` and it was posted as it
came. When the last line that is not blank holds only ``[<word>]`` or ``[/<word>]`` with a word of a chat template
(TEMPLATE_WORDS, in any ASCII case), it is removed with the white space before it, in every reply text (LiteLLM
answers, n8n ``reply`` / ``replies`` / ``output``), also next to a ``[[handoff]]`` marker. Nothing else changes.
All HTTP is mocked.
"""

import time

from odoo.tests.common import TransactionCase

from odoo.addons.im_livechat_ai.models.discuss_channel import TEMPLATE_WORDS, strip_template_lines
from odoo.addons.im_livechat_ai.models.im_livechat_channel import clean_answer, n8n_replies, openai_reply_text

from .common import ok_response
from .test_backend_handoff import BackendHandoffCase, json_response

CASES = [
    # (text, after strip_template_lines)
    ('好的，今天不營業。  \n\n[Response]', '好的，今天不營業。'),
    ('收到。\n[/INST]\r\n [user] ', '收到。'),
    ('好的\n\n[END]\u3000\n\u200b[Answer]', '好的'),
    ('好的\n[response]', '好的'),
    ('好的\n[RESPONSE]', '好的'),
    ('好的\n\ufeff[Eos]\ufeff', '好的'),
    ('好的\n[/Response]', '好的'),
    ('好的\n[Assistant]\n[Human]\n[System]\n[Question]\n[Input]\n[Instruction]\n[Context]\n[Output]\n[Reply]\n'
     '[Inst]\n[End]\n[User]', '好的'),
    # not removed
    ('請按 [Reply] 回覆', '請按 [Reply] 回覆'),
    ('好的 [Response]', '好的 [Response]'),
    ('[Response]\n您好', '[Response]\n您好'),
    ('第一行\n[Response]\n第三行', '第一行\n[Response]\n第三行'),
    ('好的\n[回應]', '好的\n[回應]'),
    ('好的\n[Responses]', '好的\n[Responses]'),
    ('好的\n[ Response ]', '好的\n[ Response ]'),
    ('好的\n[Response:]', '好的\n[Response:]'),
    ('好的\n[Response] 結尾', '好的\n[Response] 結尾'),
    ('好的\n[Response]\u2028結尾', '好的\n[Response]\u2028結尾'),  # U+2028 is white space, not a line break
    ('好的\n[AI]', '好的\n[AI]'),
    ('好的\n[Bot]', '好的\n[Bot]'),
    ('好的\n[\u0131nput]', '好的\n[\u0131nput]'),          # dotless i
    ('好的\n[R\u0435sponse]', '好的\n[R\u0435sponse]'),    # Cyrillic e
    ('好的\n\uff3bResponse\uff3d', '好的\n\uff3bResponse\uff3d'),  # full-width brackets
    ('好的\n[[handoff]]', '好的\n[[handoff]]'),
    ('好的\n[]', '好的\n[]'),
    ('好的\n[/]', '好的\n[/]'),
    ('好的\n[//end]', '好的\n[//end]'),
    ('  好的', '  好的'),  # nothing removed: the text comes back as it is
    # only template lines: nothing left
    ('[Response]', ''),
    ('\n[Response]\n[END]\n', ''),
]


class TestStripTemplateLines(TransactionCase):

    def test_rule(self):
        for text, expected in CASES:
            self.assertEqual(strip_template_lines(text), expected, repr(text))
        self.assertEqual(strip_template_lines(None), '')
        self.assertEqual(strip_template_lines(''), '')

    def test_words(self):
        self.assertEqual(len(TEMPLATE_WORDS), 15)
        for word in TEMPLATE_WORDS:
            self.assertEqual(strip_template_lines('好\n[%s]' % word), '好', word)
            self.assertEqual(strip_template_lines('好\n[/%s]' % word.upper()), '好', word)

    def test_clean_answer(self):
        self.assertEqual(clean_answer('[真人客服 小美] 好的\n[Answer]'), '好的')
        self.assertEqual(clean_answer('[客戶 陳先生] [Response]'), '')
        self.assertEqual(clean_answer('[Response]\n[客戶 陳先生]'), '[Response]\n[客戶 陳先生]')  # not at the start
        self.assertEqual(clean_answer('<think>想一想</think>[負責同事 王小明] 好的\n[/INST]\n[End]'), '好的')
        self.assertEqual(clean_answer('<|im_end|>\n[Response]'), '')

    def test_linear_time(self):
        start = time.time()
        self.assertEqual(clean_answer('好的' + '\n[Response]' * 200000), '好的')
        self.assertEqual(strip_template_lines('好的' + '\n[Response]' * 200000), '好的')
        self.assertLess(time.time() - start, 2)


class TestTemplateLinesInAnswers(BackendHandoffCase):

    def test_litellm_answer(self):
        session, job, _post, _bus = self.ask('今天營業嗎', ok_response('好的，今天不營業。  \n\n[Response]'))
        self.assertEqual(job.state, 'done', job.error)
        self.assertEqual(self.bot_messages(session).mapped('body'), ['<p>好的，今天不營業。</p>'])
        self.assertNotIn('Response', ' '.join(self.bot_messages(session).mapped('body')))

    def test_reply_text_functions(self):
        self.assertEqual(openai_reply_text({'choices': [{'message': {'content': '好的\n[/INST]'}}]}), '好的')
        self.assertEqual(n8n_replies({'replies': ['收到\n[Reply]', '[Response]', '好的 [Response]']}),
                         (['收到', '好的 [Response]'], False))

    def test_n8n_replies(self):
        session, job, _post, _bus = self.ask('有現貨嗎？', json_response({
            'replies': ['收到\n[Response]', '[客戶 陳先生] 好的，明天出貨。\n\n[END]', '請按 [Reply] 回覆']}),
            channel=self.n8n)
        self.assertEqual(job.state, 'done', job.error)
        self.assertEqual(self.bot_messages(session).mapped('body'),
                         ['<p>收到</p>', '<p>好的，明天出貨。</p>', '<p>請按 [Reply] 回覆</p>'])
        session, job, _post, _bus = self.ask('你好', json_response({'output': '好的\n[Response]'}), channel=self.n8n)
        self.assertEqual(self.bot_messages(session).mapped('body'), ['<p>好的</p>'])

    def test_template_lines_only_is_an_invalid_answer(self):
        session, job, _post, _bus = self.ask('你好', ok_response('\n[Response]\n[END]\n'))
        self.assertEqual(job.state, 'failed')
        self.assertIn('the AI answer is empty', job.error)
        # the same as for an empty answer (here: the error message of the assistant)
        empty_session, empty_job, _post, _bus = self.ask('你好', ok_response(''))
        self.assertEqual(self.bot_messages(session).mapped('body'), self.bot_messages(empty_session).mapped('body'))
        self.assertEqual(job.error, empty_job.error)
        self.assertNotIn('Response', ' '.join(self.bot_messages(session).mapped('body')))
        log = self.env['llm.api.log'].search([('job_id', '=', job.id)])
        self.assertEqual(log.mapped('status'), ['invalid_response'])
        session, job, _post, _bus = self.ask('你好', json_response({'output': '[Response]'}), channel=self.n8n)
        self.assertEqual(job.state, 'failed')
        log = self.env['llm.api.log'].search([('job_id', '=', job.id)])
        self.assertEqual(log.mapped('status'), ['invalid_response'])

    def test_template_line_after_the_handoff_marker(self):
        session, job, _post, bus = self.ask('可以轉接專人嗎', ok_response('好的\n[Response]\n[[handoff]]'))
        self.assertEqual(self.bot_messages(session).mapped('body'), ['<p>好的</p>'])
        self.assert_handed_over(session, job, bus)

    def test_template_line_before_the_handoff_marker(self):
        session, job, _post, bus = self.ask('可以轉接專人嗎', ok_response('好的\n[[handoff]]\n[Response]'))
        self.assertEqual(self.bot_messages(session).mapped('body'), ['<p>好的</p>'])
        self.assert_handed_over(session, job, bus)

    def test_n8n_output_with_marker_and_template_line(self):
        session, job, _post, bus = self.ask('可以轉接專人嗎', json_response({'output': '好的\n[Response]\n[[handoff]]'}),
                                            channel=self.n8n)
        self.assertEqual(self.bot_messages(session).mapped('body'), ['<p>好的</p>'])
        self.assert_handed_over(session, job, bus)
