# -*- coding: utf-8 -*-
import logging

from odoo import models, fields

from ..params import get_param

_logger = logging.getLogger(__name__)

# System parameter: '1' invoices every connector order once it is paid, '0'
# never does; unset follows Odoo's own rule, which invoices every POS order of
# a Saudi company (ZATCA).
AUTO_INVOICE_PARAM = 'order_connector.auto_invoice'


class PosOrder(models.Model):
    _inherit = 'pos.order'

    # Marks POS orders tracked by the TryOrder platform.
    connector_managed = fields.Boolean(
        string="Managed by Order Connector",
        default=False,
        copy=False,
    )
    connector_provider_order_id = fields.Char(
        string="TryOrder Order Code",
        copy=False,
    )
    # Latest fulfilment status pushed from the platform (accepted / ready /
    # delivered / ...). Shown as a colored badge in the order header.
    connector_status = fields.Char(
        string="Order Status",
        copy=False,
        index=True,
    )

    def write(self, vals):
        old_states = {order.id: order.state for order in self}
        res = super().write(vals)

        if 'state' in vals:
            allowed_states = ['paid', 'done', 'invoiced', 'cancel']
            for order in self:
                if not order.connector_managed:
                    continue
                old_state = old_states.get(order.id)
                new_state = order.state
                # Invoicing moves a paid order to `invoiced` (16-18) or `done`
                # (19; 20 leaves it `paid`), which the order system reads as
                # «delivered». The invoice says nothing about the food, so that
                # move is not told.
                if (old_state == 'paid' and new_state in ('invoiced', 'done')
                        and order.to_invoice):
                    continue
                if old_state != new_state and new_state in allowed_states:
                    order._order_connector_notify_status(old_state, new_state)

        return res

    def action_pos_order_paid(self):
        # Odoo's own POS invoices what its screen marked `to_invoice`, and an
        # order made through the API never passes that screen. Marking it here
        # lets the till and the payment wizard invoice it the way they invoice
        # their own orders (after the picking). Our own intake does not: it
        # calls `_order_connector_auto_invoice` itself, through Odoo's
        # `action_pos_order_invoice`.
        if not self.env.context.get('order_connector_intake'):
            for order in self:
                if not order.to_invoice and order._order_connector_can_invoice():
                    order.to_invoice = True
        return super().action_pos_order_paid()

    def _order_connector_wants_invoice(self):
        self.ensure_one()
        value = (get_param(self.env, AUTO_INVOICE_PARAM) or '').strip().lower()
        if value in ('1', 'true', 'yes', 'on'):
            return True
        if value in ('0', 'false', 'no', 'off'):
            return False
        return self.company_id.country_id.code == 'SA'

    def _order_connector_can_invoice(self, log=False):
        self.ensure_one()
        if not self.connector_managed or self.account_move \
                or not self._order_connector_wants_invoice():
            return False
        if not self._order_connector_invoice_journal():
            if log:
                _logger.warning(
                    "Order Connector: pos.order %s not invoiced: POS %s has no invoice journal",
                    self.id, self.config_id.display_name)
            return False
        if not self.partner_id:
            if log:
                _logger.warning("Order Connector: pos.order %s not invoiced: no customer", self.id)
            return False
        return True

    def _order_connector_invoice_journal(self):
        """The journal the POS invoices on: `invoice_journal_id` up to Odoo 19,
        `journal_id` on Odoo 20 (the two were merged)."""
        self.ensure_one()
        config = self.config_id
        for field in ('invoice_journal_id', 'journal_id'):
            if field in config._fields:
                return config[field]
        return config.browse()

    def _order_connector_auto_invoice(self):
        """Invoice a paid connector order once; never fails the order."""
        for order in self:
            if order.state != 'paid' or not order._order_connector_can_invoice(log=True):
                continue
            try:
                with self.env.cr.savepoint():
                    # generate_pdf=False is what Odoo's Saudi POS screen sends:
                    # no PDF and no e-mail to the customer, and on 18/19/20
                    # l10n_sa_edi_pos then reports the invoice to ZATCA at once.
                    order.with_context(generate_pdf=False).action_pos_order_invoice()
            except Exception:  # noqa: BLE001 - the order stays paid; the cashier can invoice it
                _logger.exception("Order Connector: could not invoice pos.order %s", order.id)
                continue
            order._order_connector_report_to_zatca()

    def _order_connector_report_to_zatca(self):
        """Send the new invoice to ZATCA now (16/17 wait for the cron).

        Up to Odoo 19 the invoice carries account_edi documents; Odoo 20
        replaced them with one `l10n_sa_edi.document` per invoice, which
        l10n_sa_edi_pos already posts inside `_generate_pos_order_invoice`
        when the context carries generate_pdf=False, so here only a document
        still `to_send` (a failed inline post, a journal onboarded later) is
        sent. Never fails the order."""
        self.ensure_one()
        move = self.account_move
        if not move:
            return
        try:
            with self.env.cr.savepoint():
                if 'edi_document_ids' in move._fields:
                    move.sudo().edi_document_ids.filtered(
                        lambda d: d.state == 'to_send' and d.edi_format_id._needs_web_services()
                    )._process_documents_web_services(with_commit=False)
                elif 'l10n_sa_edi_document_id' in move._fields:
                    document = move.sudo().l10n_sa_edi_document_id
                    if document and document.state == 'to_send' \
                            and hasattr(document, '_l10n_sa_post_zatca_edi'):
                        document._l10n_sa_post_zatca_edi(False)
        except Exception:  # noqa: BLE001 - the EDI cron retries it
            _logger.exception("Order Connector: ZATCA submission failed for %s", move.display_name)

    # Statuses the merchant reports from Odoo itself. A pos.order has no state
    # for either: it is `paid` when the customer pays and `done` when the
    # session closes, so without these the order system heard «ready» never
    # and «delivered» only at night.
    _CONNECTOR_FINAL = ('delivered', 'completed', 'picked_up', 'canceled', 'cancelled', 'rejected')

    def action_connector_ready(self):
        """Tell the platform the order is ready (button / list action)."""
        return self._connector_report('ready', skip=('ready',) + self._CONNECTOR_FINAL)

    def action_connector_delivered(self):
        """Tell the platform the order was handed over (button / list action)."""
        return self._connector_report('delivered', skip=self._CONNECTOR_FINAL)

    def _connector_report(self, status, skip):
        for order in self:
            if not order.connector_managed or order.state == 'cancel':
                continue
            previous = order.connector_status
            if previous in skip:
                continue
            # The badge moves at once; the webhook goes after the commit, so a
            # rolled-back click tells the platform nothing.
            order.connector_status = status
            order._order_connector_notify_status(previous, status)
        return True

    def _order_connector_notify_status(self, old_state, new_state):
        self.ensure_one()
        payload = {
            'type': 'ORDER_UPDATE_WEBHOOK',
            'source': 'pos.order',
            'data': {
                'order_id': str(self.id),
                'provider_order_id': self.connector_provider_order_id or '',
                'order_status': new_state,
                'old_status': old_state,
                'name': self.name,
                'amount_total': self.amount_total,
                'customer': self.partner_id.name if self.partner_id else None,
            },
        }
        self.env['order.connector.webhook'].notify_after_commit(payload)


class PosMakePayment(models.TransientModel):
    _inherit = 'pos.make.payment'

    def check(self):
        # 17+ settle through `_process_saved_order`, which already invoices a
        # `to_invoice` order; 16's wizard never invoices. Either way an order
        # with an invoice is skipped.
        res = super().check()
        order = self.env['pos.order'].browse(self.env.context.get('active_id', False))
        if order.exists():
            order._order_connector_auto_invoice()
        return res
