# -*- coding: utf-8 -*-
"""migrations/18.0.2.4.3: the module's texts on the Apps page and the labels of the Bot API thread fields."""
import importlib.util
from unittest.mock import patch

from odoo.modules.module import get_module_path
from odoo.tests.common import TransactionCase, tagged

VERSION = '18.0.2.4.3'
FIELDS = tuple('ai_bot_thread' + suffix for suffix in ('', '_key', '_message_id', '_reply_ids'))


@tagged('post_install', '-at_install')
class TestAppsPageTexts(TransactionCase):

    @staticmethod
    def migration():
        path = '%s/migrations/%s/post-migrate.py' % (get_module_path('im_livechat_ai'), VERSION)
        spec = importlib.util.spec_from_file_location('im_livechat_ai_mig_%s' % VERSION.replace('.', '_'), path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def setUp(self):
        super().setUp()
        self.module = self.env.ref('base.module_im_livechat_ai')

    def _chinese(self):
        self.env['res.lang']._activate_lang('zh_TW')
        self.module._update_translations('zh_TW')
        self.zh = self.module.with_context(lang='zh_TW')
        return {name: self.zh[name] for name in ('shortdesc', 'summary', 'description')}

    def test_old_module_texts_are_replaced(self):
        shipped = self._chinese()
        self.assertIn('woowtechbot', shipped['summary'])
        english = self.module.with_context(lang='en_US').summary
        self.env.flush_all()
        self.env.cr.execute("""UPDATE ir_module_module SET shortdesc = shortdesc || '{"zh_TW": "舊名稱"}',
            summary = summary || '{"zh_TW": "舊摘要"}', description = description || '{"zh_TW": "舊說明"}'
            WHERE id = %s""", (self.module.id,))
        # why the migration is needed: an ordinary reload with overwrite keeps the old text (noupdate)
        self.module._update_translations('zh_TW', overwrite=True)
        self.env.invalidate_all()
        self.assertEqual(self.zh.summary, '舊摘要')
        self.migration().migrate(self.env.cr, '18.0.1.0.0')
        self.assertEqual({name: self.zh[name] for name in shipped}, shipped)
        self.assertEqual(self.module.with_context(lang='en_US').summary, english)

    def test_thread_labels_are_replaced_and_nothing_else(self):
        self._chinese()
        Fields = self.env['ir.model.fields'].with_context(lang='zh_TW')
        labels = [Fields._get('discuss.channel', name) for name in FIELDS]
        shipped = [label.field_description for label in labels]
        other = self.env.ref('im_livechat_ai.llm_api_log_menu').with_context(lang='zh_TW')
        neighbour = self.env.ref('base.module_mail').with_context(lang='zh_TW')
        for label in labels:
            self.env.cr.execute("UPDATE ir_model_fields SET field_description = field_description || "
                                "'{\"zh_TW\": \"舊標籤\"}' WHERE id = %s", (label.id,))
        other.name = '自己改過的選單'
        neighbour.summary = '別的模組'
        self.env.flush_all()
        self.env.invalidate_all()
        self.migration().migrate(self.env.cr, '18.0.1.0.0')
        self.assertEqual([label.field_description for label in labels], shipped)
        self.assertNotIn('舊標籤', shipped)
        self.assertEqual((other.name, neighbour.summary), ('自己改過的選單', '別的模組'))

    def test_without_a_translated_language(self):
        """English only, or a language this module has no .po file for."""
        Lang = self.env.registry['res.lang']
        for installed in ([('en_US', 'English (US)')], [('en_US', 'English (US)'), ('fr_FR', 'French')]):
            with patch.object(Lang, 'get_installed', lambda self, installed=installed: installed):
                self.assertEqual(self.migration().load_texts(self.env.cr), [])

    def test_failure_does_not_stop_the_upgrade(self):
        script = self.migration()
        with patch.object(script, 'load_texts', side_effect=ValueError('private text')), \
                self.assertLogs(script._logger, 'WARNING') as logs:
            script.migrate(self.env.cr, '18.0.1.0.0')
        self.assertIn('ValueError', logs.output[0])
        self.assertNotIn('private text', logs.output[0])

    def test_fresh_install_is_not_migrated(self):
        script = self.migration()
        with patch.object(script, 'load_texts') as load:
            script.migrate(self.env.cr, None)
        load.assert_not_called()

    def test_labels_are_unique_on_the_conversation(self):
        """Odoo warns at every update about two fields of one model with the same label: the three AI products
        extend discuss.channel, so each names its fields after itself."""
        fields = self.env['discuss.channel']._fields
        for name in FIELDS:
            self.assertTrue(fields[name].string.startswith('Live Chat AI '), fields[name].string)
            self.assertEqual([n for n, field in fields.items() if field.string == fields[name].string], [name])
