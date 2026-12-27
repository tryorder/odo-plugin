# -*- coding: utf-8 -*-
import json
import logging
import re
import html
import uuid as uuid_lib

from odoo import http, SUPERUSER_ID, fields
from odoo.http import request

from ..params import get_param

_logger = logging.getLogger(__name__)


class OrderConnectorController(http.Controller):
    """HTTP API consumed by the TryOrder (service-pos) platform.

    All endpoints are protected by a shared API key sent in the ``X-Api-Key``
    header and validated against the ``order_connector.api_key`` system
    parameter (configured under Settings > Order Connector).
    """

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #
    def _check_auth(self):
        """Return None when authorised, otherwise a JSON error response."""
        expected = get_param(request.env, 'order_connector.api_key')
        provided = request.httprequest.headers.get('X-Api-Key')
        if not expected:
            return self._json({'success': False, 'error': 'API key not configured in Odoo'}, status=503)
        if not provided or provided != expected:
            return self._json({'success': False, 'error': 'Unauthorized'}, status=401)
        return None

    @staticmethod
    def _json(payload, status=200):
        OrderConnectorController._log_inbound(payload, status)
        return request.make_json_response(payload, status=status)

    @staticmethod
    def _log_inbound(payload, status):
        """Record every inbound endpoint hit in order.connector.log (best-effort)."""
        try:
            method = request.httprequest.method
            req_body = None
            if method in ('POST', 'PUT', 'PATCH'):
                req_body = (request.httprequest.get_data(as_text=True) or '')[:10000]
            success = payload.get('success') if isinstance(payload, dict) else (200 <= status < 300)
            request.env['order.connector.log'].sudo().create({
                'direction': 'inbound',
                'method': method,
                'endpoint': request.httprequest.path,
                'status_code': status,
                'success': bool(success),
                'remote_addr': request.httprequest.remote_addr,
                'request_body': req_body,
                'response_body': json.dumps(payload, default=str, ensure_ascii=False)[:10000],
            })
        except Exception:
            _logger.exception('order_connector: failed to write inbound log')

    @staticmethod
    def _body():
        try:
            raw = request.httprequest.get_data(as_text=True) or '{}'
            return json.loads(raw)
        except (ValueError, TypeError):
            return {}

    @staticmethod
    def _as_text(value):
        """Coerce a value to a string. The platform may send localized names as
        dicts ({'ar': '...', 'en': '...'}); pick en, then ar, then any value."""
        if isinstance(value, dict):
            return str(value.get('en') or value.get('ar') or next(iter(value.values()), '') or '')
        return str(value) if value is not None else ''

    @staticmethod
    def _strip_html(value):
        if not value:
            return ''
        text = re.sub(r'<[^>]*>', '', value)
        text = html.unescape(text)
        return re.sub(r'\s+', ' ', text).strip()

    @staticmethod
    def _tr(record, field, lang):
        return record.with_context(lang=lang)[field]

    @staticmethod
    def _ar_code():
        """The Arabic language code this database actually has installed.

        Odoo ships Arabic as 'ar_001', but a database may carry a country
        variant instead ('ar_SA', 'ar_EG', ...) or no Arabic at all. Odoo 17+
        raises "Invalid language code" for a language that is not installed,
        which fails the whole request, so never hardcode it. Returns None when
        the database has no Arabic.
        """
        try:
            installed = [code for code, _name in request.env['res.lang'].sudo().get_installed()]
        except Exception:  # noqa: BLE001 - a language lookup must never break a request
            _logger.exception("Order Connector: could not list installed languages")
            return None
        if 'ar_001' in installed:
            return 'ar_001'
        return next((code for code in installed if code == 'ar' or code.startswith('ar_')), None)

    @classmethod
    def _tr_ar(cls, record, field):
        """Arabic value of `field`, falling back to the English one when the
        database has no Arabic installed, so the platform still gets a name."""
        return cls._tr(record, field, cls._ar_code() or 'en_US')

    # ------------------------------------------------------------------ #
    # GET /order_connector/ping
    # ------------------------------------------------------------------ #
    @http.route('/order_connector/ping', type='http', auth='public', methods=['GET'], csrf=False)
    def ping(self, **kw):
        auth = self._check_auth()
        if auth:
            return auth
        # installed_version reflects the manifest on disk, so after deploying a
        # new build (and restarting) it shows the running code's version —
        # lets the merchant verify which build is actually live.
        module = request.env['ir.module.module'].sudo().search(
            [('name', '=', 'order_connector')], limit=1)
        return self._json({
            'success': True,
            'tenant': get_param(request.env, 'order_connector.tenant'),
            'company': request.env.company.name,
            'version': '2.0',
            'module_version': module.installed_version if module else None,
        })

    # ------------------------------------------------------------------ #
    # GET /order_connector/branches
    # ------------------------------------------------------------------ #
    @http.route('/order_connector/branches', type='http', auth='public', methods=['GET'], csrf=False)
    def branches(self, **kw):
        auth = self._check_auth()
        if auth:
            return auth
        configs = request.env['pos.config'].sudo().search([])
        data = [{
            'id': str(config.id),
            'name': config.name,
            'company': config.company_id.name if config.company_id else None,
        } for config in configs]
        # Fall back to companies if no POS is configured yet.
        if not data:
            data = [{
                'id': str(company.id),
                'name': company.name,
                'company': company.name,
            } for company in request.env['res.company'].sudo().search([])]
        return self._json({'success': True, 'branches': data})

    # ------------------------------------------------------------------ #
    # GET /order_connector/catalog
    # ------------------------------------------------------------------ #
    @http.route('/order_connector/catalog', type='http', auth='public', methods=['GET'], csrf=False)
    def catalog(self, **kw):
        auth = self._check_auth()
        if auth:
            return auth
        # When a branch (pos.config) is given, only export the products and
        # categories available in that branch, so each mapped branch receives
        # its own menu instead of every product in the database.
        config = self._resolve_catalog_config(kw.get('branch_id'))
        return self._json({
            'success': True,
            'categories': self._catalog_categories(config),
            'items': self._catalog_items(config),
            'sizes': [],
        })

    def _resolve_catalog_config(self, branch_id):
        """Return the pos.config for branch_id, or None (unfiltered)."""
        if not branch_id:
            return None
        try:
            config = request.env['pos.config'].sudo().browse(int(branch_id))
        except (ValueError, TypeError):
            return None
        return config if config.exists() else None

    def _pos_categ_field(self):
        """POS-category field on product.template: `pos_categ_ids` (many2many)
        on Odoo 17+, `pos_categ_id` (many2one) on Odoo 16."""
        return self._first_field('product.template', ['pos_categ_ids', 'pos_categ_id'])

    def _config_category_ids(self, config):
        """The pos.category ids available at this branch, expanded to include
        child categories. Returns None when the branch does not restrict
        categories (all categories available)."""
        if not config or not getattr(config, 'limit_categories', False):
            return None
        available = getattr(config, 'iface_available_categ_ids', False)
        if not available:
            return None
        return request.env['pos.category'].sudo().search(
            [('id', 'child_of', available.ids)]).ids

    def _product_domain(self, config):
        """Search domain for the products exported to a branch: available in
        POS, in the branch's company, and within its category limits."""
        domain = [('available_in_pos', '=', True)]
        if config:
            company = config.company_id
            if company:
                domain += ['|', ('company_id', '=', False), ('company_id', '=', company.id)]
            categ_ids = self._config_category_ids(config)
            if categ_ids is not None:
                field = self._pos_categ_field()
                if field:
                    domain.append((field, 'in', categ_ids))
        return domain

    def _catalog_categories(self, config=None):
        domain = []
        categ_ids = self._config_category_ids(config)
        if categ_ids is not None:
            domain = [('id', 'in', categ_ids)]
        categories = request.env['pos.category'].sudo().search(domain)
        result = []
        for cat in categories:
            result.append({
                '_id': str(cat.id),
                'remoteId': str(cat.id),
                'name_en': self._tr(cat, 'name', 'en_US'),
                'name_ar': self._tr_ar(cat, 'name'),
                'description_en': '',
                'description_ar': '',
                'parent_id': str(cat.parent_id.id) if cat.parent_id else None,
                'sort': cat.sequence,
            })
        return result

    def _base_url(self):
        """Public base URL. Uses web.base.url (set to the https public host when
        Odoo runs behind a TLS-terminating proxy) instead of host_url, which is
        http on the internal proxy hop and 301-redirects (IPD-209)."""
        base = (get_param(request.env, 'web.base.url') or '').strip() or request.httprequest.host_url
        return base.rstrip('/')

    @staticmethod
    def _gross_price(amount, taxes, currency=None, product=None):
        """The price the customer pays for `amount`, VAT included.

        Odoo's own price fields (list_price, price_extra, a combo item's
        extra_price) hold the price *before* a tax that is not included in it —
        the POS adds it at the till. The platform has one final price per
        product and adds nothing, so exporting those fields raw sold the whole
        menu VAT-free. A price-included tax (and a product with no tax at all)
        is already the final price, and compute_all leaves it untouched.
        """
        amount = amount or 0.0
        if not amount or not taxes:
            return amount
        return taxes.compute_all(amount, currency, 1, product=product)['total_included']

    def _catalog_items(self, config=None):
        base = self._base_url()
        company = (config.company_id if config else False) or request.env.company
        currency = (config.currency_id if config else False) or company.currency_id
        products = request.env['product.template'].sudo().search(self._product_domain(config))
        categ_field = self._pos_categ_field()
        result = []
        for product in products:
            # pos_categ_ids (m2m, Odoo 17+) or pos_categ_id (m2o, Odoo 16);
            # both index to the first category.
            pos_categs = product[categ_field] if categ_field else product.browse([])
            category_id = str(pos_categs[0].id) if pos_categs else None
            has_image = bool(product.image_512)
            taxes = self._company_taxes(product, company)
            is_combo = product.type == 'combo'
            result.append({
                '_id': str(product.id),
                'remoteId': str(product.id),
                'sku': product.default_code or '',
                'type': product.type,
                'name_en': self._tr(product, 'name', 'en_US'),
                'name_ar': self._tr_ar(product, 'name'),
                'description_en': self._strip_html(self._tr(product, 'description_sale', 'en_US')),
                'description_ar': self._strip_html(self._tr_ar(product, 'description_sale')),
                'price': self._gross_price(
                    product.list_price, taxes, currency, product.product_variant_id),
                'category': category_id,
                'is_disabled': not product.active,
                'image_url': f"{base}/public/product/image/{product.id}" if has_image else None,
                'add_on': self._catalog_addons(product, taxes, currency),
                'combos': self._catalog_combos(product, taxes, currency) if is_combo else [],
            })
        return result

    def _catalog_combos(self, product, taxes=None, currency=None):
        """IPD-210: export Odoo combo groups/choices so combo options sync.

        Odoo combo product -> combo_ids (product.combo, the choice groups) ->
        combo_item_ids (product.combo.item) -> product_id + extra_price.
        """
        combos = []
        for combo in getattr(product, 'combo_ids', []) or []:
            items = []
            for ci in getattr(combo, 'combo_item_ids', []) or []:
                prod = getattr(ci, 'product_id', False)
                tmpl_id = prod.product_tmpl_id.id if prod else None
                items.append({
                    'id': f"comboitem-{ci.id}",
                    'product_id': str(tmpl_id) if tmpl_id else None,
                    'name_en': self._tr(prod, 'name', 'en_US') if prod else '',
                    'name_ar': self._tr_ar(prod, 'name') if prod else '',
                    'extra_price': self._gross_price(
                        getattr(ci, 'extra_price', 0.0) or 0.0, taxes, currency),
                })
            group = {
                'id': f"combo-{combo.id}",
                'name_en': self._tr(combo, 'name', 'en_US'),
                'name_ar': self._tr_ar(combo, 'name'),
                'items': items,
            }
            # How many choices of this group one combo includes («4/4» in the
            # POS). point_of_sale adds these from Odoo 19; without them the
            # platform sold every group as a single pick, so a «choose 4
            # salads» combo allowed one (marasimalmadina, 2026-11). Absent on
            # older Odoo, where every group is one pick anyway.
            for field in ('qty_free', 'qty_max'):
                value = getattr(combo, field, None)
                if isinstance(value, int) and not isinstance(value, bool):
                    group[field] = value
            combos.append(group)
        return combos

    def _catalog_addons(self, product, taxes=None, currency=None):
        """Map Odoo product attributes -> modifier groups/options.

        Each attribute line becomes a modifier category; each of its values
        becomes a modifier (with price_extra as the option price).

        The group is named per PRODUCT and attribute, not per attribute alone.
        An attribute value (product.template.attribute.value) belongs to one
        product and carries that product's own price_extra, so a group named
        after the attribute collects one copy of "Large" per product that uses
        it — and the platform shows a group's whole option list on every item
        that links it, so the merchant sees each add-on repeated as many times
        as there are products using the attribute.
        """
        add_on = []
        for line in product.attribute_line_ids:
            attribute = line.attribute_id
            group_id = f"attr-{product.id}-{attribute.id}"
            makes_variants = attribute.create_variant != 'no_variant'
            # A value removed from the product stays as an archived
            # (ptav_active False) record; the till no longer offers it.
            values = line.product_template_value_ids.filtered(
                lambda v: getattr(v, 'ptav_active', True))
            if not values:
                continue
            category = {
                '_id': group_id,
                'remoteId': group_id,
                'name_en': self._tr(attribute, 'name', 'en_US'),
                'name_ar': self._tr_ar(attribute, 'name'),
                'description_en': '',
                'description_ar': '',
                # An attribute that makes variants (a size) is one pick out of
                # its values, as the till's configurator asks it; one that
                # does not (an extra) stays optional.
                'min_selection': 1 if makes_variants else 0,
                'max_selection': 1 if makes_variants or attribute.display_type in ('radio', 'select', 'color') else len(values),
                'status': True,
            }
            for ptav in values:
                add_on.append({
                    'modifierCategory': category,
                    'modifier': {
                        '_id': f"ptav-{ptav.id}",
                        'remoteId': f"ptav-{ptav.id}",
                        'name_en': self._tr(ptav, 'name', 'en_US'),
                        'name_ar': self._tr_ar(ptav, 'name'),
                        'price': self._gross_price(ptav.price_extra, taxes, currency),
                        'category': group_id,
                    },
                })
        return add_on

    # ------------------------------------------------------------------ #
    # POST /order_connector/orders
    # ------------------------------------------------------------------ #
    @http.route('/order_connector/orders', type='http', auth='public', methods=['POST'], csrf=False)
    def create_order(self, **kw):
        auth = self._check_auth()
        if auth:
            return auth

        body = self._body()
        order = body.get('order') or {}
        items = order.get('items') or []
        if not items:
            return self._json({'success': False, 'error': 'order.items is required'}, status=422)

        try:
            record, kind = self._create_order(order, items)
        except ValueError as exc:
            _logger.warning("Order Connector create_order rejected: %s", exc)
            return self._json({'success': False, 'error': str(exc)}, status=422)
        except Exception as exc:  # noqa: BLE001 - surface any ORM error to the platform
            _logger.exception("Order Connector create_order failed")
            return self._json({'success': False, 'error': str(exc)}, status=500)

        name = (record.name or record.pos_reference) if kind == 'pos' else record.name
        return self._json({
            'success': True,
            'order_id': str(record.id),
            'order_name': name,
            'state': record.state,
            'kind': kind,
        })

    def _existing_order(self, order):
        """The order already made for this platform order, or None.

        The platform retries a send it got no answer to (a timeout, a 5xx
        after the commit), and each retry used to make another pos.order of
        the same ticket: the till cooked it twice and the stock moved twice.
        `provider_order_id` is the platform's own id for the order, kept on
        every order this connector makes (`connector_provider_order_id`), so
        a repeat is answered with the order it already made.
        """
        reference = self._as_text(order.get('provider_order_id'))
        if not reference:
            return None, None
        env = request.env
        pos_order = env['pos.order'].sudo().search(
            [('connector_provider_order_id', '=', reference), ('state', '!=', 'cancel')],
            order='id desc', limit=1)
        if pos_order:
            return pos_order, 'pos'
        sale_order = env['sale.order'].sudo().search(
            [('connector_provider_order_id', '=', reference), ('state', '!=', 'cancel')],
            order='id desc', limit=1)
        if sale_order:
            return sale_order, 'sale'
        return None, None

    def _create_order(self, order, items):
        """Prefer a pos.order so the order shows in Point of Sale > Orders.
        Falls back to a sale.order when no POS session is available or the
        pos.order can't be built (wrapped in a savepoint so a failed attempt
        rolls back cleanly and doesn't leave a half-created order).

        A platform order this connector already made is answered with that
        order, never made again (see _existing_order)."""
        existing, kind = self._existing_order(order)
        if existing is not None:
            _logger.info("Order Connector: %s %s already made for platform order %s; not made again",
                         kind, existing.id, order.get('provider_order_id'))
            return existing, kind

        session = None
        try:
            session = self._resolve_open_session(order.get('branch_id'))
        except Exception:  # noqa: BLE001
            _logger.exception("Order Connector: could not resolve a POS session")

        if session:
            try:
                with request.env.cr.savepoint():
                    return self._build_pos_order(order, items, session), 'pos'
            except ValueError:
                raise
            except Exception:  # noqa: BLE001
                _logger.exception("Order Connector: pos.order failed; falling back to sale.order")

        return self._build_sale_order(order, items), 'sale'

    def _resolve_open_session(self, branch_id):
        """Return an opened pos.session for the branch's POS config, opening one
        if needed. Returns None if none can be obtained (caller falls back)."""
        env = request.env
        config = None
        if branch_id:
            try:
                cfg = env['pos.config'].sudo().browse(int(branch_id))
                config = cfg if cfg.exists() else None
            except (ValueError, TypeError):
                config = None
        if not config:
            config = env['pos.config'].sudo().search([], limit=1)
        if not config:
            return None

        # A config allows only one non-closed session. It may be 'opened' or
        # still in 'opening_control' (cashier launched the POS but has not
        # confirmed the opening balance). Reuse it — trying to create another
        # raises "Another session is already opened" and the order would fall
        # back to a sale.order.
        session = env['pos.session'].sudo().search(
            [('config_id', '=', config.id), ('state', 'in', ('opening_control', 'opened'))],
            limit=1, order='id desc')
        if session:
            self._open_session(session)
            return session if session.state == 'opened' else None

        try:
            session = env['pos.session'].sudo().create({'config_id': config.id, 'user_id': SUPERUSER_ID})
            self._open_session(session)
            return session if session.state == 'opened' else None
        except Exception:  # noqa: BLE001
            _logger.exception("Order Connector: could not open a POS session for config %s", config.id)
            return None

    def _open_session(self, session):
        """Move a session from 'opening_control' to 'opened'.

        Up to Odoo 18, action_pos_session_open() does it. On Odoo 19 that
        method only prepares the session and the actual opening is done by
        set_opening_control(); on Odoo 20 action_pos_session_open() no longer
        exists and set_opening_control() does everything. Call what exists,
        with the expected opening balance so no cash difference is recorded."""
        if session.state == 'opened':
            return
        try:
            # Odoo 20 dropped action_pos_session_open(): set_opening_control()
            # alone takes the session from opening_control to opened.
            prepare = getattr(session, 'action_pos_session_open', None)
            if prepare:
                prepare()
            # With cash control the session waits for the opening balance:
            # `set_opening_control` on 18+, `set_cashbox_pos` on 16/17. The
            # expected balance field (cash_register_balance_start) is gone in
            # 20, where the opening balance is read from the last session.
            confirm = getattr(session, 'set_opening_control', None) or getattr(session, 'set_cashbox_pos', None)
            if session.state != 'opened' and confirm:
                confirm(getattr(session, 'cash_register_balance_start', 0.0) or 0.0, '')
        except Exception:  # noqa: BLE001
            _logger.exception("Order Connector: could not open POS session %s", session.id)

    @staticmethod
    def _order_type_label(order_type):
        """Readable label for the order type (delivery / pickup / dinein / ...)."""
        if not order_type:
            return ''
        key = str(order_type).lower().replace('-', '_').replace(' ', '_')
        return {
            'delivery': 'Delivery',
            'pickup': 'Pickup',
            'pick_up': 'Pickup',
            'dinein': 'Dine In',
            'dine_in': 'Dine In',
            'drivethru': 'Drive Thru',
            'drive_thru': 'Drive Thru',
        }.get(key, str(order_type).replace('_', ' ').title())

    @staticmethod
    def _first_field(model, candidates):
        """Return the first of `candidates` that exists on `model` (note field
        names differ across Odoo versions), else None."""
        fields = request.env[model].sudo()._fields
        for name in candidates:
            if name in fields:
                return name
        return None

    def _delivery_product(self):
        """Find or create the shared 'Delivery Fee' service product used to
        represent the order's delivery fee as a line."""
        Product = request.env['product.product'].sudo()
        prod = Product.search([('default_code', '=', 'ORDER_DELIVERY_FEE')], limit=1)
        if not prod:
            prod = Product.create({
                'name': 'Delivery Fee',
                'default_code': 'ORDER_DELIVERY_FEE',
                'type': 'service',
                'sale_ok': True,
                'purchase_ok': False,
                'available_in_pos': True,
                'taxes_id': [(6, 0, [])],
                'list_price': 0.0,
            })
        return prod

    # The order-level note field: `general_note` on Odoo 16-18,
    # `general_customer_note` on 19 and 20 (a sale.order keeps `note`).
    _POS_ORDER_NOTE_FIELDS = ('general_customer_note', 'general_note', 'note')

    # Normalize the raw discount labels the platform sends into the names
    # merchants expect to see in Odoo.
    _DISCOUNT_LABELS = {
        'discount': 'Order Discount',
        'order discount': 'Order Discount',
        'coupon': 'Coupon Discount',
        'coupon discount': 'Coupon Discount',
        'wallet': 'Wallet Discount',
        'wallet balance': 'Wallet Discount',
        'wallet discount': 'Wallet Discount',
        'points': 'Loyalty Points Discount',
        'loyalty': 'Loyalty Points Discount',
        'loyalty points': 'Loyalty Points Discount',
        'loyalty points discount': 'Loyalty Points Discount',
    }

    def _discount_label(self, label):
        """Map a raw discount label to the display name shown in Odoo, e.g.
        'Wallet Balance' -> 'Wallet Discount'. Unknown labels get a
        ' Discount' suffix unless they already carry one."""
        text = self._as_text(label).strip()
        if not text:
            return 'Order Discount'
        key = text.lower()
        if key in self._DISCOUNT_LABELS:
            return self._DISCOUNT_LABELS[key]
        return text if key.endswith('discount') else '%s Discount' % text

    def _discount_product(self, label=None):
        """Find or create the service product used to represent an order-level
        discount as a negative line. Each discount type gets its own product so
        the backend Products list (which shows the product, not the line label)
        reads e.g. 'Coupon Discount' / 'Wallet Discount' instead of a single
        generic 'Order Discount' for every source."""
        display = self._discount_label(label)
        if display == 'Order Discount':
            code = 'ORDER_DISCOUNT'  # keep the original code for back-compat
        else:
            slug = re.sub(r'[^A-Z0-9]+', '_', display.upper()).strip('_')
            code = 'ORDER_DISCOUNT_%s' % slug
        Product = request.env['product.product'].sudo()
        prod = Product.search([('default_code', '=', code)], limit=1)
        if not prod:
            prod = Product.create({
                'name': display,
                'default_code': code,
                'type': 'service',
                'sale_ok': True,
                'purchase_ok': False,
                'available_in_pos': True,
                'taxes_id': [(6, 0, [])],
                'list_price': 0.0,
            })
        return prod

    @staticmethod
    def _is_wallet_label(label):
        """True for a wallet-balance component, in English or Arabic."""
        text = (label or '').lower()
        return 'wallet' in text or 'محفظ' in text

    def _discount_components(self, order):
        """Normalize the order-level DISCOUNTS (coupon, loyalty points, manual
        discount) into (label, amount) pairs, each drawn as its own line.

        Wallet balance is deliberately excluded: it is prepaid money, i.e. a
        payment tender, and is recorded as a POS payment (see
        _wallet_in_breakdown / the payment block), never as a negative untaxed
        line — such a line corrupts the invoice tax base and ZATCA rejects the
        e-invoice. The exclusion is done here so this module is safe even if an
        older platform version still sends wallet inside `discounts`."""
        components = []
        breakdown = order.get('discounts')
        if isinstance(breakdown, (list, tuple)) and breakdown:
            for component in breakdown:
                if not isinstance(component, dict):
                    continue
                amount = float(component.get('amount') or 0)
                if not amount:
                    continue
                label = self._as_text(component.get('label')) or 'Discount'
                if self._is_wallet_label(label):
                    continue  # wallet -> payment, never a discount line
                components.append((label, amount))
            # When a breakdown is sent it is authoritative: do not fall back to
            # the aggregate `discount`, which older versions summed WITH wallet.
            return components

        discount = float(order.get('discount') or 0)
        if discount:
            components.append(('Discount', discount))
        return components

    def _wallet_in_breakdown(self, order):
        """Wallet amount found inside the `discounts` breakdown (sent by older
        platform versions). It is recorded as a payment, not a line."""
        breakdown = order.get('discounts')
        if not isinstance(breakdown, (list, tuple)):
            return 0.0
        total = 0.0
        for component in breakdown:
            if isinstance(component, dict) and self._is_wallet_label(self._as_text(component.get('label'))):
                total += float(component.get('amount') or 0)
        return total

    @staticmethod
    def _company_taxes(variant, company):
        """The product's sales taxes for this company (all of them if none match)."""
        taxes = variant.taxes_id
        if taxes and company:
            taxes = taxes.filtered(lambda t: t.company_id == company) or taxes
        return taxes

    def _taxed_discount_lines(self, order, bases, currency, partner):
        """Turn the order-level discounts into lines that carry the taxes of the
        lines they reduce, as Odoo's own global discount (pos_discount) does.

        A negative line WITHOUT tax lowers the total but leaves the tax of the
        products untouched, so the e-invoice's tax no longer equals 15% of its
        taxable amount and ZATCA rejects it (BR-CO-17, BR-S-06, BR-S-09,
        BR-KSA-84, BR-KSA-F-04). A negative line WITH the products' tax is what
        l10n_sa_edi reports as a document-level allowance, and it lowers the
        taxable amount and the tax together.

        `bases` is a list of (taxes, amount incl. tax) for every product/add-on
        line. Each discount is split over the tax groups in proportion to their
        amount; whatever exceeds the products (e.g. a coupon also covering the
        untaxed delivery fee) stays untaxed, like the delivery line.

        Returns [(label, taxes, price_unit, subtotal, subtotal_incl)]."""
        groups = {}
        for taxes, gross in bases:
            if gross <= 0:
                continue
            key = tuple(sorted(taxes.ids)) if taxes else ()
            if key in groups:
                groups[key][1] += gross
            else:
                groups[key] = [taxes, gross]
        no_tax = request.env['account.tax'].browse()
        result = []
        for label, amount in self._discount_components(order):
            capacity = sum(g[1] for g in groups.values())
            covered = min(amount, capacity)
            shares = []
            left = covered
            active = [g for g in groups.values() if g[1] > 0]
            for i, group in enumerate(active):
                if i == len(active) - 1:
                    share = left
                else:
                    share = currency.round(covered * group[1] / capacity)
                share = min(share, group[1])
                if share > 0:
                    shares.append((group[0], share))
                    group[1] -= share
                    left -= share
            rest = amount - (covered - left)
            if rest > 0.0001:
                shares.append((no_tax, rest))
            for taxes, share in shares:
                price_unit = -share
                if taxes:
                    # A tax that is not included in the price adds itself on
                    # top, so scale the unit price for the line to total -share.
                    factor = taxes.compute_all(1.0, currency, 1, partner=partner)['total_included']
                    if factor and abs(factor - 1.0) > 0.000001:
                        price_unit = -share / factor
                subtotal, subtotal_incl = self._tax_amounts(taxes, currency, partner, price_unit, 1)
                result.append((label, taxes, price_unit, subtotal, subtotal_incl))
        return result

    def _next_pos_sequence(self, session):
        """Next per-session order sequence number (used to build a unique
        pos_reference), mirroring how the POS numbers its own orders."""
        last = request.env['pos.order'].sudo().search(
            [('session_id', '=', session.id)], order='sequence_number desc', limit=1)
        return (last.sequence_number or 0) + 1

    def _wallet_payment_method(self, session):
        """A POS payment method dedicated to wallet balance, matched by name
        (English or Arabic) among the session's methods. Returns None when the
        merchant has no wallet method configured (the caller then falls back to
        the order's normal method), so wallet is still a payment, not a line."""
        methods = session.payment_method_ids or session.config_id.payment_method_ids
        for m in methods:
            name = (m.name or '')
            if 'wallet' in name.lower() or 'محفظ' in name:
                return m
        return None

    def _pos_payment_method(self, session, payment_type):
        """Pick the POS payment method matching the order's payment type:
        a cash method for offline/cash, otherwise a non-cash (card) method.
        Falls back to any available method."""
        methods = session.payment_method_ids or session.config_id.payment_method_ids
        if not methods:
            methods = request.env['pos.payment.method'].sudo().search(
                [('company_id', '=', session.company_id.id)])
        if not methods:
            return request.env['pos.payment.method'].sudo().browse(False)

        def is_cash(m):
            mtype = getattr(m, 'type', None)
            if mtype:
                return mtype == 'cash'
            return bool(getattr(m, 'is_cash_count', False))

        want_cash = (payment_type or '').lower() in ('offline', 'cash', 'cod', 'cash_on_delivery')
        cash = methods.filtered(is_cash)
        non_cash = methods - cash
        if want_cash:
            return (cash or methods)[:1]
        return (non_cash or methods)[:1]

    @staticmethod
    def _localized(value, lang):
        """Pick one language out of a localized value ({en,ar} dict)."""
        if isinstance(value, dict):
            return str(value.get(lang) or '')
        return ''

    def _addon_names_from_id(self, mod_id):
        """Resolve an add-on's English & Arabic names from its Odoo source,
        using Odoo's own translations so the option matches the UI language
        (the same way the main product line does). The catalog exports add-on
        ids as 'ptav-<id>' (a product attribute value) and combo items as
        'comboitem-<id>'; a plain integer is a product id as the catalog
        exports it (a product.template, see _addon_template).
        Returns (en, ar) with '' when unresolved."""
        mod_id = self._as_text(mod_id)
        if not mod_id:
            return '', ''
        env = request.env
        try:
            m = re.match(r'^ptav-(\d+)$', mod_id)
            if m:
                rec = env['product.template.attribute.value'].sudo().browse(int(m.group(1)))
                if rec.exists():
                    return self._tr(rec, 'name', 'en_US'), self._tr_ar(rec, 'name')
            m = re.match(r'^comboitem-(\d+)$', mod_id)
            if m:
                ci = env['product.combo.item'].sudo().browse(int(m.group(1)))
                if ci.exists() and ci.product_id:
                    return self._tr(ci.product_id, 'name', 'en_US'), self._tr_ar(ci.product_id, 'name')
            if mod_id.isdigit():
                prod = env['product.template'].sudo().browse(int(mod_id))
                if prod.exists():
                    return self._tr(prod, 'name', 'en_US'), self._tr_ar(prod, 'name')
        except Exception:  # noqa: BLE001 - fall back to the order-supplied name
            _logger.exception("Order Connector: could not resolve add-on name for %s", mod_id)
        return '', ''

    def _addon_template(self, mod_id):
        """The catalog product an add-on stands for, or an empty recordset.

        A POS that sells its add-ons as products of their own (an espresso
        shot with its recipe and stock, a flavour at 3.00) exports them in the
        catalog like any product, and the platform may offer one as an option
        of a drink. Such an option comes back with the product's own catalog
        id — the product.template id, the plain number `_catalog_items`
        exports — and is booked as a line of THAT product, so its price, tax,
        recipe and stock are the product's and move once. Anything else
        ('ptav-…' is a variant value, 'comboitem-…' a combo pick, a word a
        platform-side label) is not a product and takes the service line.
        """
        mod_id = self._as_text(mod_id)
        if not mod_id or not mod_id.isdigit():
            return request.env['product.template'].sudo().browse()
        template = request.env['product.template'].sudo().browse(int(mod_id))
        return template if template.exists() else template.browse()

    def _addon_product(self, name_value, mod_id=None):
        """Find or create a POS service product for an order add-on / combo
        option, so each selected option shows as its own order line.

        The product is named in both English and Arabic so the order line
        reads in the user's language, and carries NO internal reference so the
        line shows a clean product name (not "[ORDER_ADDON_x]") — the backend
        order list renders the product's display name, not the line label.

        Names come from Odoo's own translations (resolved from the option id)
        when available, so they localize even when the order only carried one
        language; otherwise the order-supplied name is used."""
        en_odoo, ar_odoo = self._addon_names_from_id(mod_id)
        en = en_odoo or self._localized(name_value, 'en') or self._as_text(name_value)
        ar = ar_odoo or self._localized(name_value, 'ar')
        display = (en or ar or 'Add-on').strip()

        Product = request.env['product.product'].sudo()
        # Reuse our own add-on products (service / POS / no reference), matched
        # by their English name. The default_code filter keeps us from touching
        # real catalog products (which normally carry a reference).
        prod = Product.with_context(lang='en_US').search([
            ('name', '=', display),
            ('type', '=', 'service'),
            ('available_in_pos', '=', True),
            ('sale_ok', '=', True),
            ('purchase_ok', '=', False),
            ('default_code', '=', False),
        ], limit=1)
        if not prod:
            prod = Product.with_context(lang='en_US').create({
                'name': display,
                'type': 'service',
                'sale_ok': True,
                'purchase_ok': False,
                'available_in_pos': True,
                'taxes_id': [(6, 0, [])],
                'list_price': 0.0,
            })
        ar_lang = self._ar_code()
        if ar and ar_lang and ar != display:
            try:
                prod.with_context(lang=ar_lang).write({'name': ar})
            except Exception:  # noqa: BLE001 - translation is best-effort
                _logger.exception("Order Connector: could not set Arabic add-on name")
        return prod

    def _net_unit(self, gross, taxes, currency, partner=None, product=None):
        """Turn the price the customer paid (VAT included) into a line's unit price.

        The platform always sends what it charged, and it charges from a menu
        that is now exported VAT-included (`_gross_price`). A tax that is not
        included in the price adds itself on top of price_unit, so the unit
        price has to be the amount before it — otherwise the order totals 15%
        more than was collected, and an online order records that larger amount
        as paid. A price-included tax (or none) needs nothing.
        """
        if not gross or not taxes:
            return gross
        factor = taxes.compute_all(1.0, currency, 1, product=product, partner=partner)['total_included']
        return gross / factor if factor else gross

    def _tax_amounts(self, taxes, currency, partner, unit_price, qty, product=None):
        """Return (subtotal_excl, subtotal_incl) for a line, applying `taxes`."""
        if taxes:
            res = taxes.compute_all(unit_price, currency, qty, product=product, partner=partner)
            return res['total_excluded'], res['total_included']
        return unit_price * qty, unit_price * qty

    def _variant_for(self, template, modifiers):
        """The product.product a line's choices name, as the till's configurator picks it.

        The catalog sends a product's attribute values as options `ptav-<id>`.
        Booking the template's first variant and each value as a line of its
        own put «Coffee (Small)» + «Large» on the order, the wrong variant for
        stock, the kitchen and the receipt.

        Returns (variant, [(modifier, ptav)] of this product's own values,
        the other modifiers: combo picks, add-ons of other builds).
        """
        Ptav = request.env['product.template.attribute.value'].sudo()
        picked, others = [], []
        for modifier in modifiers:
            ptav = Ptav.browse()
            ref = str(modifier.get('id') or '')
            if ref.startswith('ptav-') and ref[5:].isdigit():
                ptav = Ptav.browse(int(ref[5:])).exists()
            if ptav and ptav.product_tmpl_id == template:
                picked.append((modifier, ptav))
            else:
                others.append(modifier)

        variant = template.product_variant_id
        chosen = Ptav.browse([v.id for _m, v in picked])
        if chosen.filtered(lambda v: v.attribute_id.create_variant != 'no_variant'):
            try:
                # Values the customer was not asked for take the till's default.
                combination = template._get_first_possible_combination(necessary_values=chosen)
                found = template._get_variant_for_combination(combination)
                if not found and template.has_dynamic_attributes() \
                        and template._is_combination_possible(combination):
                    found = template._create_product_variant(combination)
                if found:
                    variant = found
                else:
                    _logger.warning("Order Connector: no variant of %s for %s; using %s",
                                    template.display_name, chosen.ids, variant.display_name)
            except Exception:  # noqa: BLE001 - an order is never refused over this
                _logger.exception("Order Connector: could not resolve the variant of %s", template.display_name)
        return variant, picked, others

    def _combo_picks(self, template, modifiers):
        """Split a combo product's modifiers into its picks and the rest.

        Returns ([(modifier, product.combo.item)], other modifiers). Empty
        picks when the product is not a combo, the POS has no combo lines
        (before Odoo 17) or no modifier names an item of this combo.
        """
        if template.type != 'combo' or 'combo_parent_id' not in request.env['pos.order.line']._fields:
            return [], modifiers
        Item = request.env['product.combo.item'].sudo()
        picks, others = [], []
        for modifier in modifiers:
            ref = str(modifier.get('id') or '')
            item = Item.browse()
            if ref.startswith('comboitem-') and ref[10:].isdigit():
                item = Item.browse(int(ref[10:])).exists()
            if item and item.product_id and item.combo_id in template.combo_ids:
                picks.append((modifier, item))
            else:
                others.append(modifier)
        return picks, others

    @staticmethod
    def _combo_shares(gross, picks, currency):
        """Split one combo's price (VAT included) over its picks.

        Weighted by each pick's own list price times its count (equal shares
        when none is priced), the last pick taking the rounding, so the
        children add up to exactly what the customer paid for the combo.
        """
        weights = [max(item.product_id.lst_price or 0.0, 0.0) * float(m.get('qty') or 1) for m, item in picks]
        if not any(weights):
            weights = [float(m.get('qty') or 1) for m, _item in picks]
        total = sum(weights)
        shares, left = [], gross
        for index, weight in enumerate(weights):
            share = left if index == len(weights) - 1 else currency.round(gross * weight / total)
            shares.append(share)
            left -= share
        return shares

    def _build_pos_order(self, order, items, session):
        env = request.env
        ProductTemplate = env['product.template'].sudo()
        config = session.config_id
        company = config.company_id or env.company
        currency = config.currency_id or company.currency_id
        partner = self._resolve_partner(order.get('customer') or {})
        line_note_field = self._first_field('pos.order.line', ['customer_note', 'note'])

        lines = []
        amount_total = 0.0
        amount_tax = 0.0
        item_notes = []
        discount_bases = []  # (taxes, amount incl. tax) of each product/add-on line
        combo_children = []  # (parent line uuid, [child line vals]) of each combo
        for item in items:
            template_id = item.get('product_id')
            if not template_id:
                continue
            try:
                template = ProductTemplate.browse(int(template_id))
            except (ValueError, TypeError):
                template = ProductTemplate.browse(False)
            if not template.exists():
                raise ValueError(f"Unknown product_id {template_id}")

            variant, picked, modifiers = self._variant_for(template, item.get('modifiers') or [])
            picks, modifiers = self._combo_picks(template, modifiers)
            qty = float(item.get('qty') or 1)
            # Use the price the platform sends, including 0 (e.g. a free-product
            # coupon). Only fall back to the Odoo list price when no price is
            # sent at all — `or` would wrongly treat 0 as missing.
            taxes = self._company_taxes(variant, company)

            item_price = item.get('price')
            # A price the platform sends is VAT-included; Odoo's own list_price
            # is already a unit price, so only the former is converted.
            price = (
                self._net_unit(float(item_price), taxes, currency, partner, variant)
                if item_price is not None else template.list_price
            )
            # The product's own attribute values (a size, a milk) are part of
            # the product, as at the till: their price goes into the line and
            # their names onto it, with no line of their own.
            for modifier, _ptav in picked:
                price += self._net_unit(
                    float(modifier.get('price') or 0), taxes, currency, partner
                ) * float(modifier.get('qty') or 1)

            children = []
            if picks:
                # A combo is booked as the till books it: the combo product at
                # 0 and one child line per pick carrying its share of the price
                # (plus the pick's own extra), taxed as the pick's product.
                # Odoo 17+ invoice a combo line as a section with no amount, so
                # a price left on the parent never reached the invoice and the
                # entry did not balance.
                gross = self._gross_price(price, taxes, currency, variant)
                price, taxes = 0.0, taxes.browse()
                Line = env['pos.order.line']
                for (modifier, combo_item), share in zip(picks, self._combo_shares(gross, picks, currency)):
                    child = combo_item.product_id
                    units = float(modifier.get('qty') or 1)
                    child_taxes = self._company_taxes(child, company)
                    unit_gross = share / units + float(modifier.get('price') or 0)
                    unit_price = self._net_unit(unit_gross, child_taxes, currency, partner, child)
                    child_qty = units * qty
                    child_sub, child_incl = self._tax_amounts(
                        child_taxes, currency, partner, unit_price, child_qty, child)
                    amount_total += child_incl
                    amount_tax += child_incl - child_sub
                    discount_bases.append((child_taxes, child_incl))
                    child_vals = {
                        'product_id': child.id,
                        'qty': child_qty,
                        'price_unit': unit_price,
                        'price_subtotal': child_sub,
                        'price_subtotal_incl': child_incl,
                        'discount': 0.0,
                        'tax_ids': [(6, 0, child_taxes.ids if child_taxes else [])],
                        'full_product_name': self._as_text(modifier.get('name')) or child.display_name,
                    }
                    if 'combo_item_id' in Line._fields:
                        child_vals['combo_item_id'] = combo_item.id
                    children.append(child_vals)

            # Main product line at its own price (add-ons are their own lines
            # below, not folded into this price).
            subtotal, subtotal_incl = self._tax_amounts(taxes, currency, partner, price, qty, variant)
            amount_total += subtotal_incl
            amount_tax += subtotal_incl - subtotal
            if not picks:
                discount_bases.append((taxes, subtotal_incl))

            line_note = self._as_text(item.get('note')) if item.get('note') else ''
            display_name = self._as_text(item.get('name')) or variant.name
            if picked:
                display_name = '%s (%s)' % (display_name, ', '.join(
                    self._as_text(m.get('name')) or self._tr(v, 'name', 'en_US') for m, v in picked))
            if line_note:
                # The pos.order backend form shows neither customer_note nor a
                # per-line note column, so also collect notes to append to the
                # order's General Notes where they are actually visible.
                display_name = '%s\nNote: %s' % (display_name, line_note)
                item_notes.append('%s: %s' % (
                    self._as_text(item.get('name')) or variant.name, line_note))

            line_vals = {
                'product_id': variant.id,
                'qty': qty,
                'price_unit': price,
                'price_subtotal': subtotal,
                'price_subtotal_incl': subtotal_incl,
                'discount': 0.0,
                'tax_ids': [(6, 0, taxes.ids if taxes else [])],
                'full_product_name': display_name,
            }
            if line_note_field and line_note:
                line_vals[line_note_field] = line_note
            # 17+ keep the values a line was made with; variant ones are
            # already in the product, so only the others go here.
            extras = [v.id for _m, v in picked if v.attribute_id.create_variant == 'no_variant']
            if extras and 'attribute_value_ids' in env['pos.order.line']._fields:
                line_vals['attribute_value_ids'] = [(6, 0, extras)]
            if children:
                # The children are created after the order, under their parent
                # (combo_parent_id), which is found back by the uuid set here.
                line_vals['uuid'] = str(uuid_lib.uuid4())
                combo_children.append((line_vals['uuid'], children))
            lines.append((0, 0, line_vals))

            # Selected add-ons / combo options as their own lines so they show
            # in the order with their quantity and price. They carry the parent
            # product's taxes, so the order total is unchanged versus folding
            # the add-on price into the main line.
            for modifier in modifiers:
                mod_qty = float(modifier.get('qty') or 1) * qty
                mod_name_value = modifier.get('name')
                # An add-on that is a catalog product of its own is booked as
                # a line of that product, with the product's own taxes; any
                # other add-on rides on a service product named after it and
                # carries the parent's taxes.
                addon_template = self._addon_template(modifier.get('id'))
                if addon_template:
                    addon = addon_template.product_variant_id
                    mod_taxes = self._company_taxes(addon, company)
                else:
                    addon = self._addon_product(mod_name_value, modifier.get('id'))
                    mod_taxes = taxes
                mod_price = self._net_unit(
                    float(modifier.get('price') or 0), mod_taxes, currency, partner, addon)
                mod_sub, mod_incl = self._tax_amounts(mod_taxes, currency, partner, mod_price, mod_qty, addon)
                amount_total += mod_incl
                amount_tax += mod_incl - mod_sub
                discount_bases.append((mod_taxes, mod_incl))
                lines.append((0, 0, {
                    'product_id': addon.id,
                    'qty': mod_qty,
                    'price_unit': mod_price,
                    'price_subtotal': mod_sub,
                    'price_subtotal_incl': mod_incl,
                    'discount': 0.0,
                    'tax_ids': [(6, 0, mod_taxes.ids if mod_taxes else [])],
                    'full_product_name': self._as_text(mod_name_value) or addon.name,
                }))

        if not lines:
            raise ValueError('No resolvable products in order.items')

        # Delivery fee as its own (untaxed) line so it counts toward the total.
        delivery_fee = float(order.get('delivery_fee') or 0)
        if delivery_fee:
            dp = self._delivery_product()
            lines.append((0, 0, {
                'product_id': dp.id,
                'qty': 1,
                'price_unit': delivery_fee,
                'price_subtotal': delivery_fee,
                'price_subtotal_incl': delivery_fee,
                'discount': 0.0,
                'tax_ids': [(6, 0, [])],
                'full_product_name': dp.name,
            }))
            amount_total += delivery_fee

        # Order-level discounts (coupon / loyalty points / manual discount) each
        # as its own labeled negative line carrying the taxes of the products it
        # reduces, so the tax goes down with the total (ZATCA). Wallet balance
        # is NOT a discount and never appears here — it is recorded as a
        # payment further below.
        for label, taxes, price_unit, subtotal, subtotal_incl in self._taxed_discount_lines(
                order, discount_bases, currency, partner):
            dpp = self._discount_product(label)
            lines.append((0, 0, {
                'product_id': dpp.id,
                'qty': 1,
                'price_unit': price_unit,
                'price_subtotal': subtotal,
                'price_subtotal_incl': subtotal_incl,
                'discount': 0.0,
                'tax_ids': [(6, 0, taxes.ids)],
                'full_product_name': dpp.name,
            }))
            amount_total += subtotal_incl
            amount_tax += subtotal_incl - subtotal

        PosOrder = env['pos.order']
        pos_vals = {
            'session_id': session.id,
            'company_id': company.id,
            'partner_id': partner.id,
            'pricelist_id': config.pricelist_id.id if config.pricelist_id else False,
            'lines': lines,
            'amount_tax': amount_tax,
            'amount_total': amount_total,
            'amount_paid': 0.0,
            'amount_return': 0.0,
            'connector_managed': True,
            'connector_provider_order_id': order.get('provider_order_id') or '',
        }
        # Odoo 18's POS frontend loads synced orders and calls
        # `pos_reference.includes(...)`. An unset Char field comes back as
        # `false` (not null), which `?.` does not guard, so the Orders/Refund
        # screen white-screens. Always give the order a real pos_reference and
        # sequence_number (and a uuid on 17+), like a real POS order. From Odoo
        # 19 the POS mints both itself on create (`_complete_values_from_session`,
        # from the config's own sequences, the shape the till and the order
        # name expect), so there they are left to it.
        if not hasattr(config, '_get_next_order_refs'):
            seq = self._next_pos_sequence(session)
            pos_vals['sequence_number'] = seq
            pos_vals['pos_reference'] = 'Order %05d-%03d-%04d' % (0, session.id, seq)
        if 'uuid' in PosOrder._fields:
            pos_vals['uuid'] = str(uuid_lib.uuid4())
        order_note = self._as_text(order.get('note'))
        type_label = self._order_type_label(order.get('order_type'))
        if type_label:
            order_note = ('Order Type: %s\n%s' % (type_label, order_note)).strip()
        if item_notes:
            order_note = ('%s\n\nItem Notes:\n- %s' % (
                order_note, '\n- '.join(item_notes))).strip()
        note_field = self._first_field('pos.order', self._POS_ORDER_NOTE_FIELDS)
        if note_field and order_note:
            pos_vals[note_field] = order_note

        pos_order = PosOrder.sudo().create(pos_vals)
        for parent_uuid, children in combo_children:
            parent = pos_order.lines.filtered(lambda line: line.uuid == parent_uuid)[:1]
            env['pos.order.line'].sudo().create([
                dict(child, order_id=pos_order.id, combo_parent_id=parent.id) for child in children])

        # Register the tender via add_payment. The wallet balance is prepaid
        # money and is always recorded as its OWN payment (never a discount line
        # — a negative untaxed line breaks ZATCA e-invoicing).
        #
        # The rest of the tender depends on the payment type:
        #   - online / prepaid: already collected by the platform -> record it
        #     as paid and finalize the order.
        #   - cash / offline (pay at pickup or on delivery): NOT collected yet ->
        #     leave it for the cashier to settle in the POS. We do not auto-mark
        #     it paid; it stays a valid (referenced) unpaid order so it does not
        #     wrongly show as paid.
        method = self._pos_payment_method(session, order.get('payment_type'))
        # Wallet comes as `wallet_amount` (current platform) or inside the
        # `discounts` breakdown (older versions). Both describe the same prepaid
        # money, so take the larger rather than summing (no double-count).
        wallet_amount = max(float(order.get('wallet_amount') or 0),
                            self._wallet_in_breakdown(order))
        wallet_amount = min(wallet_amount, amount_total) if wallet_amount > 0 else 0.0
        is_cash = (order.get('payment_type') or '').lower() in (
            'offline', 'cash', 'cod', 'cash_on_delivery')
        try:
            if wallet_amount > 0:
                wallet_method = self._wallet_payment_method(session) or method
                if wallet_method:
                    pos_order.sudo().add_payment({
                        'pos_order_id': pos_order.id,
                        'amount': wallet_amount,
                        'payment_method_id': wallet_method.id,
                        'payment_date': fields.Datetime.now(),
                    })
            remaining = amount_total - wallet_amount
            # Record the remainder as paid only for prepaid (online) orders.
            if method and remaining > 0.005 and not is_cash:
                pos_order.sudo().add_payment({
                    'pos_order_id': pos_order.id,
                    'amount': remaining,
                    'payment_method_id': method.id,
                    'payment_date': fields.Datetime.now(),
                })
            # Finalize only when the order is actually fully paid (online, or
            # fully covered by wallet). A cash order with an unpaid remainder
            # stays draft for the cashier to settle.
            paid = sum(pos_order.payment_ids.mapped('amount'))
            if pos_order.state == 'draft' and pos_order.payment_ids and paid + 0.01 >= amount_total:
                pos_order.with_context(order_connector_intake=True).action_pos_order_paid()
                pos_order._order_connector_auto_invoice()
        except Exception:  # noqa: BLE001 - the order still has a valid reference even if payment fails
            _logger.exception("Order Connector: could not pay pos order %s", pos_order.id)

        # A draft pos.order keeps Odoo's default name "/" (a paid one is named
        # by Odoo itself); give it the reference the till would: Odoo 17+ name
        # an order through _compute_order_name(), 16 through the config's
        # order-ref sequence.
        if not pos_order.name or pos_order.name == '/':
            ref = None
            try:
                if hasattr(pos_order, '_compute_order_name'):
                    ref = pos_order.sudo()._compute_order_name(session)
                elif getattr(config, 'sequence_id', False):
                    ref = config.sequence_id.sudo().next_by_id()
            except Exception:  # noqa: BLE001
                ref = None
            pos_order.name = ref or ('Order/%s' % pos_order.id)

        return pos_order

    def _build_sale_order(self, order, items):
        env = request.env
        ProductTemplate = env['product.template'].sudo()

        partner = self._resolve_partner(order.get('customer') or {})
        # sale.order.line taxes: `tax_ids` on Odoo 19, `tax_id` before.
        tax_field = self._first_field('sale.order.line', ['tax_ids', 'tax_id']) or 'tax_id'
        company = env.company
        currency = company.currency_id

        order_lines = []
        discount_bases = []  # (taxes, amount incl. tax) of each product line
        for item in items:
            template_id = item.get('product_id')
            if not template_id:
                continue
            try:
                template = ProductTemplate.browse(int(template_id))
            except (ValueError, TypeError):
                template = ProductTemplate.browse(False)
            if not template.exists():
                raise ValueError(f"Unknown product_id {template_id}")

            variant = self._variant_for(template, item.get('modifiers') or [])[0]
            qty = float(item.get('qty') or 1)
            # Use the price the platform sends, including 0 (e.g. a free-product
            # coupon). Only fall back to the Odoo list price when no price is
            # sent at all — `or` would wrongly treat 0 as missing.
            taxes = self._company_taxes(variant, company)

            item_price = item.get('price')
            price = (
                self._net_unit(float(item_price), taxes, currency, partner, variant)
                if item_price is not None else template.list_price
            )

            name_parts = [self._as_text(item.get('name')) or template.name]
            product_addons = []  # add-ons that are catalog products: their own lines
            for modifier in item.get('modifiers') or []:
                mod_name = self._as_text(modifier.get('name')) or modifier.get('id')
                mod_price = float(modifier.get('price') or 0)
                addon_template = self._addon_template(modifier.get('id'))
                if addon_template:
                    product_addons.append((addon_template, modifier, mod_name, mod_price))
                    continue
                # Fold modifier prices into the line so the order total matches.
                # The label keeps the price the customer saw; the line carries
                # the amount before a tax that is added on top of it.
                price += self._net_unit(mod_price, taxes, currency, partner) * float(modifier.get('qty') or 1)
                name_parts.append(f"+ {mod_name}" + (f" ({mod_price})" if mod_price else ''))
            if item.get('note'):
                name_parts.append(str(item['note']))

            order_lines.append((0, 0, {
                'product_id': variant.id,
                'product_uom_qty': qty,
                'price_unit': price,
                'name': '\n'.join(self._as_text(p) for p in name_parts if p),
            }))
            discount_bases.append(
                (taxes, self._tax_amounts(taxes, currency, partner, price, qty, variant)[1]))

            # An add-on that is a catalog product of its own (see
            # _addon_template) is a line of that product, at its own taxes.
            for addon_template, modifier, mod_name, mod_price in product_addons:
                addon = addon_template.product_variant_id
                mod_taxes = self._company_taxes(addon, company)
                mod_qty = float(modifier.get('qty') or 1) * qty
                mod_unit = self._net_unit(mod_price, mod_taxes, currency, partner, addon)
                order_lines.append((0, 0, {
                    'product_id': addon.id,
                    'product_uom_qty': mod_qty,
                    'price_unit': mod_unit,
                    'name': self._as_text(mod_name) or addon.name,
                }))
                discount_bases.append(
                    (mod_taxes, self._tax_amounts(mod_taxes, currency, partner, mod_unit, mod_qty, addon)[1]))

        if not order_lines:
            raise ValueError('No resolvable products in order.items')

        # Delivery fee as its own (untaxed) line so it counts toward the total.
        delivery_fee = float(order.get('delivery_fee') or 0)
        if delivery_fee:
            dp = self._delivery_product()
            order_lines.append((0, 0, {
                'product_id': dp.id,
                'product_uom_qty': 1,
                'price_unit': delivery_fee,
                'name': dp.name,
                tax_field: [(6, 0, [])],
            }))

        # Order-level discounts (coupon / loyalty points / manual discount) each
        # as its own labeled negative line carrying the taxes of the products it
        # reduces, so the tax goes down with the total (ZATCA).
        for label, taxes, price_unit, _sub, _incl in self._taxed_discount_lines(
                order, discount_bases, currency, partner):
            dpp = self._discount_product(label)
            order_lines.append((0, 0, {
                'product_id': dpp.id,
                'product_uom_qty': 1,
                'price_unit': price_unit,
                'name': dpp.name,
                tax_field: [(6, 0, taxes.ids)],
            }))

        note_bits = []
        if order.get('order_type'):
            note_bits.append(f"Order Type: {self._order_type_label(order.get('order_type'))}")
        if order.get('note'):
            note_bits.append(str(order['note']))
        if order.get('payment_type'):
            note_bits.append(f"Payment: {order['payment_type']}")

        sale_order = env['sale.order'].sudo().create({
            'partner_id': partner.id,
            'order_line': order_lines,
            'client_order_ref': order.get('provider_order_id') or '',
            'note': '\n'.join(note_bits),
            'connector_managed': True,
            'connector_provider_order_id': order.get('provider_order_id') or '',
        })

        # Confirm so it becomes a real sales order (state -> 'sale').
        try:
            sale_order.action_confirm()
        except Exception:  # noqa: BLE001 - keep the draft order if confirmation fails
            _logger.exception("Order Connector: could not confirm sale order %s", sale_order.name)

        return sale_order

    def _resolve_partner(self, customer):
        env = request.env
        Partner = env['res.partner'].sudo()
        phone = (customer.get('phone') or '').strip()
        name = (customer.get('name') or 'TryOrder Customer').strip()

        partner = Partner.browse(False)
        if phone:
            # res.partner.mobile was removed in Odoo 19 (phone only); match on
            # mobile too only where the field still exists (16/17/18).
            if 'mobile' in Partner._fields:
                domain = ['|', ('phone', '=', phone), ('mobile', '=', phone)]
            else:
                domain = [('phone', '=', phone)]
            partner = Partner.search(domain, limit=1)
        if not partner:
            partner = Partner.create({
                'name': name,
                'phone': phone or False,
                'email': customer.get('email') or False,
            })
        return partner

    # ------------------------------------------------------------------ #
    # PUT /order_connector/orders/<id>/status
    # ------------------------------------------------------------------ #
    @http.route('/order_connector/orders/<int:order_id>/status', type='http', auth='public',
                methods=['PUT', 'POST'], csrf=False)
    def update_order_status(self, order_id, **kw):
        auth = self._check_auth()
        if auth:
            return auth

        body = self._body()
        status = (body.get('status') or '').lower()
        env = request.env

        pos_order = env['pos.order'].sudo().browse(order_id)
        if pos_order.exists():
            return self._apply_status(pos_order, status, is_pos=True)

        sale_order = env['sale.order'].sudo().browse(order_id)
        if sale_order.exists():
            return self._apply_status(sale_order, status, is_pos=False)

        return self._json({'success': False, 'error': 'Order not found'}, status=404)

    def _apply_status(self, order, status, is_pos):
        # Always record the latest platform status in the order note so
        # intermediate statuses (pending/preparing/ready/...) are reflected;
        # terminal statuses also transition the order state.
        self._record_status_note(order, status)
        # Store the latest status on its own field so it can render as a
        # colored badge in the order header (pos.order only).
        if status and 'connector_status' in order._fields:
            try:
                order.connector_status = status
            except Exception:  # noqa: BLE001 - never fail the status update on this
                _logger.exception("Order Connector: could not set connector_status on %s", order.id)
        try:
            if status in ('canceled', 'cancelled', 'rejected'):
                if is_pos:
                    # An invoiced order is already reported to ZATCA; cancelling
                    # it here would leave that invoice standing. It takes a
                    # refund (credit note) at the till, so only the badge moves.
                    if order.account_move:
                        _logger.warning(
                            "Order Connector: pos.order %s is invoiced (%s); not cancelled, refund it",
                            order.id, order.account_move.display_name)
                    elif order.state != 'cancel':
                        order.write({'state': 'cancel'})
                else:
                    order._action_cancel() if hasattr(order, '_action_cancel') else order.action_cancel()
            elif status in ('completed', 'delivered', 'done', 'picked_up'):
                # Only finalize an order that is actually paid. Forcing
                # state='done' on an unpaid draft creates a "Posted" order with
                # 0 paid and blocks the POS session from closing. The status is
                # still recorded in the note above for unpaid orders.
                if is_pos and order.state == 'paid' and hasattr(order, 'action_pos_order_done'):
                    order.action_pos_order_done()
            elif status in ('confirmed', 'accepted') and not is_pos and order.state in ('draft', 'sent'):
                order.action_confirm()
        except Exception:  # noqa: BLE001 - status is recorded in the note regardless
            _logger.exception("Order Connector: could not transition order %s to %s", order.id, status)

        return self._json({'success': True, 'order_id': str(order.id),
                           'state': order.state, 'status': status})

    def _record_status_note(self, order, status):
        note_field = self._first_field(order._name, self._POS_ORDER_NOTE_FIELDS)
        if not note_field or not status:
            return
        try:
            existing = order[note_field] or ''
            label = 'Status: %s' % status
            if existing.rstrip().endswith(label):
                return  # don't duplicate the same trailing status
            order[note_field] = existing + ('\n' if existing else '') + label
        except Exception:  # noqa: BLE001
            _logger.exception("Order Connector: could not record status note on %s", order.id)
