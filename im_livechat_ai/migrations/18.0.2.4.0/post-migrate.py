# -*- coding: utf-8 -*-
"""18.0.2.4.0: the AI receives the visitors also while no operator is online.

The new switch "Answer When No Operator Is Online" is on for every channel (its column default); it only has an
effect where the AI is on. Default texts nobody changed are put in the site's language. One help text changed, so
this module's translations are reloaded (contract 3.13), as in 18.0.2.3.0.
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
    # The default texts come from the module's code translations: independent of the reload below.
    try:
        with cr.savepoint():
            changed = api.Environment(cr, SUPERUSER_ID, {})['im_livechat.channel']._ai_localize_default_texts()
        _logger.info("im_livechat_ai 18.0.2.4.0: default texts put in the site's language on %s channel(s)", changed)
    except Exception as e:  # noqa: BLE001 - texts only: the visitors get them in their language anyway
        _logger.warning("im_livechat_ai 18.0.2.4.0: default texts not put in the site's language (%s): %s",
                        type(e).__name__, ''.join(traceback.format_tb(e.__traceback__)).rstrip())
    # Translations are labels only: a failure here must not stop the upgrade.
    try:
        with cr.savepoint():
            langs = reload_translations(cr)
    except Exception as e:  # noqa: BLE001 - the type name and code frames, never the text (contract 3.9)
        _logger.warning("im_livechat_ai 18.0.2.4.0: the translations of this module could not be reloaded "
                        "(%s); load them from Settings > Translations > Load a Translation: %s",
                        type(e).__name__, ''.join(traceback.format_tb(e.__traceback__)).rstrip())
        return
    if langs:
        _logger.info("im_livechat_ai 18.0.2.4.0: translations of this module reloaded over the old ones (%s)",
                     ', '.join(langs))
