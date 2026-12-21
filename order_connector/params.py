# -*- coding: utf-8 -*-
"""System parameters across Odoo versions.

Odoo 20 replaced ``ir.config_parameter.get_param`` / ``set_param`` with typed
accessors (``get_str`` / ``set_str`` and friends); 16-19 have only the old
pair. Every read and write of a connector parameter goes through here.
"""


def get_param(env, key, default=False):
    """The parameter's value as a string, `default` when unset or empty."""
    params = env['ir.config_parameter'].sudo()
    if hasattr(params, 'get_str'):
        value = params.get_str(key, default='')
        return value if value else default
    return params.get_param(key, default=default)


def set_param(env, key, value):
    params = env['ir.config_parameter'].sudo()
    if hasattr(params, 'set_str'):
        return params.set_str(key, value)
    return params.set_param(key, value)
