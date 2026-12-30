# -*- coding: utf-8 -*-
"""18.0.2.4.3: the translated texts an upgrade leaves old.

Odoo creates the record of a module on the Apps page (base.module_<name>) as noupdate, and never loads a new
translation over the old one of a noupdate record, not even in the reload of this module's translations of an
earlier upgrade: the name, summary and description stay in the old wording. The four Bot API thread fields of
the conversations have new labels (one name per product), and Odoo keeps the old translation of a label whose
English changed.

Only these records are written, in the installed languages other than English, from this module's .po files. No
other translation is touched, whether shipped or edited by an administrator.
"""
import logging
import traceback

from odoo import SUPERUSER_ID, api
from odoo.tools.translate import TranslationImporter, get_po_paths

_logger = logging.getLogger(__name__)

MODULE = 'im_livechat_ai'
XMLIDS = {
    'base.module_im_livechat_ai',
    'im_livechat_ai.field_discuss_channel__ai_bot_thread',
    'im_livechat_ai.field_discuss_channel__ai_bot_thread_key',
    'im_livechat_ai.field_discuss_channel__ai_bot_thread_message_id',
    'im_livechat_ai.field_discuss_channel__ai_bot_thread_reply_ids',
}


def load_texts(cr):
    """Load the translations of XMLIDS over the stored ones. Returns the language codes that have a .po file."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    importer = TranslationImporter(cr, verbose=False)
    langs = []
    for code, _name in env['res.lang'].get_installed():
        paths = [] if code == 'en_US' else list(get_po_paths(MODULE, code))
        for path in paths:
            importer.load_file(path, code, xmlids=XMLIDS)
        if paths:
            langs.append(code)
    importer.save(force_overwrite=True)
    return langs


def migrate(cr, version):
    if not version:
        return
    # Texts only: a failure here must not stop the upgrade.
    try:
        with cr.savepoint():
            langs = load_texts(cr)
    except Exception as e:  # noqa: BLE001 - the type name and code frames, never the text (contract 3.9)
        _logger.warning("im_livechat_ai 18.0.2.4.3: the module's texts on the Apps page could not be "
                        "translated again (%s): %s",
                        type(e).__name__, ''.join(traceback.format_tb(e.__traceback__)).rstrip())
        return
    if langs:
        _logger.info("im_livechat_ai 18.0.2.4.3: the module's texts on the Apps page and the Bot API thread "
                     "labels translated again (%s)", ', '.join(langs))
