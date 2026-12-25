# -*- coding: utf-8 -*-
"""18.0.2.2.1: English source text for the "AI Bot" contact tag.

The tag of the AI bot partners (data/ai_data.xml, noupdate) was seeded in
Chinese, so on an existing database its en_US value would stay Chinese
forever. Only the seeded text is replaced; a name an administrator changed is
kept. The old text stays the zh_TW value unless there already is one, so a
zh_TW site shows exactly what it showed before.

The module's default bot partner keeps its name: a partner's name is one plain
text, shown to visitors, and belongs to the site.
"""
import logging

from odoo.tools import SQL

_logger = logging.getLogger(__name__)

OLD_NAME = 'AI 機器人'
NEW_NAME = 'AI Bot'


def migrate(cr, version):
    if not version:
        return
    cr.execute(SQL(
        """UPDATE res_partner_category
              SET name = jsonb_build_object('zh_TW', %(old)s::text) || name
                         || jsonb_build_object('en_US', %(new)s::text)
            WHERE id IN (SELECT res_id FROM ir_model_data
                          WHERE module = 'im_livechat_ai' AND model = 'res.partner.category'
                            AND name = 'partner_category_ai_bot')
              AND name->>'en_US' = %(old)s""", old=OLD_NAME, new=NEW_NAME))
    if cr.rowcount:
        _logger.info("im_livechat_ai 18.0.2.2.1: the source text of the AI bot tag is now English")
