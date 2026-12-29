# -*- coding: utf-8 -*-
"""18.0.2.3.0 (contract v1.5): the Bot API of a woowtechbot / MausBot server is a third backend.

Nothing of an existing database changes: LiteLLM and n8n connections answer as before, and the four new
conversation columns start empty. Five help texts of the AI connection now name the new backend, so their
translations are reloaded (contract 3.13): Odoo keeps the old translation of a text whose source changed, and an
administrator would read the old Chinese under the new field. As in 18.0.2.0.0, this module's .po files are loaded
over the existing translations of the module's own records, for the installed languages other than English; the
values of records that other modules own too are put back.
"""
import json
import logging
import traceback

from odoo import SUPERUSER_ID, api
from odoo.tools import SQL

_logger = logging.getLogger(__name__)

MODULE = 'im_livechat_ai'


def shared_translations(env):
    """Raw translated values of this module's records that other modules own too (the core models it
    extends), as (table, column, id, value): put back after the reload."""
    cr = env.cr
    cr.execute("""SELECT DISTINCT d.model, d.res_id FROM ir_model_data d
                    JOIN ir_model_data o ON o.model = d.model AND o.res_id = d.res_id AND o.module <> d.module
                   WHERE d.module = %s ORDER BY d.model, d.res_id""", (MODULE,))
    kept = []
    for model_name, res_id in cr.fetchall():
        if model_name not in env:
            continue
        model = env[model_name]
        for name, field in model._fields.items():
            if not (field.translate and field.store and field.column_type):
                continue
            cr.execute(SQL('SELECT %s FROM %s WHERE id = %s', SQL.identifier(name), SQL.identifier(model._table),
                           res_id))
            row = cr.fetchone()
            if row:
                kept.append((model._table, name, res_id, row[0]))
    return kept


def reload_translations(cr):
    """Load im_livechat_ai's .po files over the existing translations of this module's own records, for
    the installed languages other than English. Returns the language codes."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    langs = [code for code, _name in env['res.lang'].get_installed() if code != 'en_US']
    if not langs:
        return langs
    kept = shared_translations(env)
    env.flush_all()
    env['ir.module.module'].search([('name', '=', MODULE)])._update_translations(filter_lang=langs, overwrite=True)
    for table, column, res_id, value in kept:
        cr.execute(SQL('UPDATE %s SET %s = %s WHERE id = %s', SQL.identifier(table), SQL.identifier(column),
                       None if value is None else json.dumps(value), res_id))
    env.invalidate_all()
    return langs


def migrate(cr, version):
    if not version:
        return
    # Translations are labels only: a failure here must not stop the upgrade.
    try:
        with cr.savepoint():
            langs = reload_translations(cr)
    except Exception as e:  # noqa: BLE001 - the type name and code frames, never the text (contract 3.9)
        _logger.warning("im_livechat_ai 18.0.2.3.0: the translations of this module could not be reloaded "
                        "(%s); load them from Settings > Translations > Load a Translation: %s",
                        type(e).__name__, ''.join(traceback.format_tb(e.__traceback__)).rstrip())
        return
    if langs:
        _logger.info("im_livechat_ai 18.0.2.3.0: translations of this module reloaded over the old ones (%s)",
                     ', '.join(langs))
