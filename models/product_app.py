# -*- coding: utf-8 -*-
"""The app menu, managed from the Odoo product master.

A merchant runs the till from Odoo and wants the ordering app's menu to come
from the same product master, without rebuilding anything for it: which
products the app sells, which app section each one sits in, and which
optional add-ons (an extra shot, a syrup, cream) a drink offers — where every
add-on is one of the merchant's own products, with its price, its BoM and its
stock. Required choices (a size, a milk) stay on Attributes & Variants, which
the catalog already exports as options and the order books as the exact
variant.

Three things on the product, exported by the catalog (controllers/main.py):

* ``order_app_available`` — «Available in ORDER App», beside «Available in
  POS». Off, the product is not exported at all (an add-on product is still
  offered inside a group: it need not be sold on its own).
* ``order_app_category_id`` — the app section («Promotions», «Hot Drinks»),
  managed under TryOrder › App Categories; exported as category ``app-<id>``
  in place of the POS category. Unset, the POS category stands.
* ``order_app_addon_group_ids`` — the optional add-on groups, managed under
  TryOrder › Add-on Groups; exported as option groups ``app-addon-<id>``
  whose options are ``prod-<template id>``, so an ordered add-on reaches the
  intake as the product it is and is booked as a line of it.
"""
from odoo import api, fields, models


class OrderConnectorCategory(models.Model):
    _name = 'order.connector.category'
    _description = 'TryOrder App Category'
    _order = 'sequence, id'

    name = fields.Char(string="Name (English)", required=True, translate=False)
    name_ar = fields.Char(string="Name (Arabic)")
    sequence = fields.Integer(default=10, help="Order of the section in the app.")
    active = fields.Boolean(default=True)
    product_ids = fields.One2many(
        'product.template', 'order_app_category_id', string="Products")
    product_count = fields.Integer(compute='_compute_product_count')

    @api.depends('product_ids')
    def _compute_product_count(self):
        for category in self:
            category.product_count = len(category.product_ids)


class OrderConnectorAddonGroup(models.Model):
    _name = 'order.connector.addon.group'
    _description = 'TryOrder App Add-on Group'
    _order = 'sequence, id'

    name = fields.Char(string="Name (English)", required=True, translate=False)
    name_ar = fields.Char(string="Name (Arabic)")
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    required = fields.Boolean(
        string="Required",
        help="The customer must pick at least one option (the minimum below, or 1).")
    min_selection = fields.Integer(
        string="Minimum", default=0,
        help="Fewest options the customer must pick. 0 = none, unless Required.")
    max_selection = fields.Integer(
        string="Maximum", default=0,
        help="Most options the customer may pick. 0 = no limit (every option).")
    line_ids = fields.One2many(
        'order.connector.addon.line', 'group_id', string="Add-ons", copy=True)
    product_ids = fields.Many2many(
        'product.template', 'order_connector_addon_group_product',
        'group_id', 'product_id', string="Offered on")
    product_count = fields.Integer(compute='_compute_product_count')

    @api.depends('product_ids')
    def _compute_product_count(self):
        for group in self:
            group.product_count = len(group.product_ids)

    def _export_min(self):
        self.ensure_one()
        minimum = max(0, self.min_selection)
        return max(1, minimum) if self.required else minimum

    def _export_max(self, option_count):
        self.ensure_one()
        return self.max_selection if self.max_selection > 0 else max(option_count, 1)


class OrderConnectorAddonLine(models.Model):
    _name = 'order.connector.addon.line'
    _description = 'TryOrder App Add-on'
    _order = 'sequence, id'

    group_id = fields.Many2one(
        'order.connector.addon.group', required=True, ondelete='cascade', index=True)
    product_id = fields.Many2one(
        'product.template', string="Product", required=True, ondelete='cascade',
        domain="[('sale_ok', '=', True)]",
        help="The product the add-on is. Its price, taxes, BoM and stock are the product's own.")
    sequence = fields.Integer(default=10)
    max_qty = fields.Integer(
        string="Max per order line", default=0,
        help="How many of this add-on one line may carry. 0 = the group's maximum.")

    _sql_constraints = [
        ('product_once_per_group', 'unique(group_id, product_id)',
         'A product is listed once per add-on group.'),
    ]


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    order_app_available = fields.Boolean(
        string="Available in ORDER App",
        default=True,
        help="Export this product to the TryOrder app. Off, it is not sold in "
             "the app on its own; it may still be offered inside an add-on group.")
    order_app_category_id = fields.Many2one(
        'order.connector.category', string="App Category", ondelete='set null',
        help="The app section this product sits in. Empty: its POS category.")
    order_app_sequence = fields.Integer(
        string="App Order", default=0,
        help="Order of the product inside its app section (lowest first).")
    order_app_addon_group_ids = fields.Many2many(
        'order.connector.addon.group', 'order_connector_addon_group_product',
        'product_id', 'group_id', string="Optional Add-ons",
        help="Add-on groups offered on this product in the app. Required choices "
             "(a size, a milk) stay on Attributes & Variants.")
