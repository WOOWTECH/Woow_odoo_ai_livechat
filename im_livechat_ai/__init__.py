# -*- coding: utf-8 -*-

from . import controllers
from . import models


def post_init_hook(env):
    """The default bot's name in the site's language (a new install only)."""
    env['im_livechat.ai.assistant']._localize_default_bot()


def uninstall_hook(env):
    """The access tokens live in an SQL-only column that Odoo does not know
    as a field: drop it, so no token stays in the database."""
    env.cr.execute("ALTER TABLE im_livechat_channel DROP COLUMN IF EXISTS ai_api_token_secret")
