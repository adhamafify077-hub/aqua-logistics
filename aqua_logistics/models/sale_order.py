from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.fields import Command, Domain

from .account_move import PAYMENT_KINDS


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    aqua_payment_kind = fields.Selection(PAYMENT_KINDS, 'Payment Kind', default='credit', required=True)
    aqua_container_count = fields.Integer(compute='_compute_aqua_container_count')
    aqua_no_stock = fields.Boolean(compute='_compute_aqua_no_stock')

    @api.depends('order_line.aqua_container_id')
    def _compute_aqua_container_count(self):
        for order in self:
            order.aqua_container_count = len(order.order_line.aqua_container_id)

    @api.depends('warehouse_id', 'state')
    def _compute_aqua_no_stock(self):
        for order in self:
            order.aqua_no_stock = order.state in ('draft', 'sent') and not self.env[
                'aqua.container']._get_sellable_stock(order.warehouse_id)

    @api.onchange('warehouse_id')
    def _onchange_aqua_warehouse(self):
        """Keep on the quotation only what the chosen warehouse holds."""
        if self.state not in ('draft', 'sent'):
            return
        stock = self.env['aqua.container']._get_sellable_stock(self.warehouse_id)
        held = {product for products in stock.values() for product in products}
        gone = self._aqua_goods_lines().filtered(lambda l: l.product_id._origin not in held)
        if gone:
            self.order_line -= gone
        for line in self.order_line.filtered(lambda l: not l.display_type):
            products = stock.get(line.aqua_container_id._origin, {})
            if line.aqua_container_id and (
                    not products or line.product_id and line.product_id._origin not in products):
                line.aqua_container_id = False
                line.aqua_supplier_id = False
                line._aqua_fill_container()
            elif line.aqua_supplier_id._origin not in {container.partner_id for container in stock}:
                line.aqua_supplier_id = False

    def _get_product_catalog_domain(self):
        stock = self.env['aqua.container']._get_sellable_stock(self.warehouse_id)
        held = {product.id for products in stock.values() for product in products}
        return super()._get_product_catalog_domain() & (Domain('type', '=', 'service') | Domain('id', 'in', held))

    def _aqua_goods_lines(self):
        return self.order_line.filtered(
            lambda l: not l.display_type and not l.is_downpayment and l.product_id.type == 'consu')

    def action_confirm(self):
        for order in self.filtered(lambda o: o.state in ('draft', 'sent')):
            notice = order._aqua_check_missing() or order._aqua_check_short()
            if notice:
                return notice
        return super().action_confirm()

    def _aqua_stop(self, kind, title, rows):
        """Show a dialog from the form, or raise an error for any other caller."""
        self.ensure_one()
        if self.env.context.get('aqua_dialog'):
            return self.env['aqua.notice']._open(kind, title, rows, sale_order_id=self.id)
        raise UserError(f'{self.name}: {title}\n' + '\n'.join(
            f"- {row.get('label')}: {row.get('result') or row.get('place') or ''}" for row in rows))

    def _aqua_check_missing(self):
        """Every goods line must say which container it is sold from."""
        self.ensure_one()
        goods = self._aqua_goods_lines()
        unsorted = goods.product_id.filtered(lambda p: not p.is_storable)._aqua_filter_shipment_products()
        if unsorted:
            raise UserError(_(
                "%s is sold after sorting. Choose the sorted products (sizes or grades) on the order lines.",
                ', '.join(unsorted.mapped('display_name'))))
        rows = [{
            'line_no': index,
            'label': line.product_id.display_name,
            'quantity': line.product_uom_qty,
            'result': _("Container"),
        } for index, line in enumerate(self.order_line.filtered(lambda l: not l.display_type), 1)
            if line in goods and not line.aqua_container_id]
        return rows and self._aqua_stop('sale_missing', _("The sales order cannot be confirmed"), rows)

    def _aqua_get_split(self, line):
        """Return how the quantity of the line is covered: its own container first, then the others."""
        self.ensure_one()
        product = line.product_id
        available = self.env['aqua.container']._get_available_by_container(product, self.warehouse_id)
        for other in self._aqua_goods_lines() - line:
            if other.product_id == product and other.aqua_container_id in available:
                available[other.aqua_container_id] -= other.product_uom_id._compute_quantity(
                    other.product_uom_qty, product.uom_id)
        needed = line.product_uom_id._compute_quantity(line.product_uom_qty, product.uom_id)
        own = line.aqua_container_id
        own_available = max(available.pop(own, 0.0), 0.0)
        rows = [(own, own_available, min(own_available, needed))]
        left = needed - rows[0][2]
        for container, quantity in available.items():
            if product.uom_id.compare(left, 0.0) <= 0:
                break
            if product.uom_id.compare(quantity, 0.0) > 0:
                taken = min(quantity, left)
                rows.append((container, quantity, taken))
                left -= taken
        return rows, needed, max(left, 0.0)

    def _aqua_check_short(self):
        self.ensure_one()
        for line in self._aqua_goods_lines():
            rows, needed, left = self._aqua_get_split(line)
            uom = line.product_id.uom_id
            if uom.compare(rows[0][1], needed) >= 0:
                continue
            values = [{
                'label': container.consignment_no,
                'available': available,
                'quantity': taken,
                'result': _("%(taken)s of %(available)s", taken=taken, available=available),
            } for container, available, taken in rows]
            values.append({'label': _("Required"), 'quantity': needed, 'is_total': True, 'result': str(needed)})
            title = _("The quantity is more than what is available in the container")
            if not uom.is_zero(left):
                values.append({
                    'label': _("Not available in any container"), 'quantity': left, 'is_total': True,
                    'result': str(left)})
                return self._aqua_stop('sale_none', title, values)
            action = self._aqua_stop('sale_short', title, values)
            self.env['aqua.notice'].browse(action['res_id']).sale_line_id = line
            return action
        return False

    def _aqua_split_line(self, line):
        """Keep on the line what its container holds and add a line per container for the rest."""
        self.ensure_one()
        rows, _needed, left = self._aqua_get_split(line)
        if not line.product_id.uom_id.is_zero(left):
            raise UserError(_("The rest of the quantity is not available in any other container."))
        shares = [(container, taken) for container, _available, taken in rows if taken > 0]
        uom = line.product_id.uom_id
        for index, (container, taken) in enumerate(shares):
            quantity = uom._compute_quantity(taken, line.product_uom_id)
            price = line.price_unit
            if index == 0:
                line.write({'aqua_container_id': container.id, 'product_uom_qty': quantity})
                line.price_unit = price
            else:
                self.write({'order_line': [Command.create({
                    'product_id': line.product_id.id,
                    'product_uom_id': line.product_uom_id.id,
                    'product_uom_qty': quantity,
                    'price_unit': price,
                    'discount': line.discount,
                    'tax_ids': [Command.set(line.tax_ids.ids)],
                    'sequence': line.sequence,
                    'aqua_container_id': container.id,
                })]})

    def _prepare_invoice(self):
        return {**super()._prepare_invoice(), 'aqua_payment_kind': self.aqua_payment_kind}

    def action_aqua_view_containers(self):
        return self.order_line.aqua_container_id._get_records_action(name=_("Shipment Tracking"))


class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    # A sum of prices has no meaning in the sales statement.
    price_unit = fields.Float(aggregator='avg')

    # A line starts from the supplier, the container or the product: each choice narrows the other two.
    aqua_container_id = fields.Many2one(
        'aqua.container', 'Container', index='btree_not_null', ondelete='restrict',
        domain="[('id', 'in', aqua_available_container_ids)]")
    aqua_supplier_id = fields.Many2one(
        'res.partner', 'Supplier', compute='_compute_aqua_supplier_id', store=True, readonly=False,
        domain="[('id', 'in', aqua_available_supplier_ids)]")
    aqua_available_supplier_ids = fields.Many2many('res.partner', compute='_compute_aqua_available')
    aqua_available_container_ids = fields.Many2many('aqua.container', compute='_compute_aqua_available')
    aqua_available_product_ids = fields.Many2many('product.product', compute='_compute_aqua_available')
    # A value filled by the system does not narrow the other lists, so the user can still change his choice.
    aqua_auto_container_id = fields.Many2one('aqua.container', 'Proposed Container', copy=False)
    aqua_auto_product_id = fields.Many2one('product.product', 'Proposed Product', copy=False)
    aqua_consignment_no = fields.Char(related='aqua_container_id.consignment_no', string='Consignment Number')
    aqua_unit_no = fields.Char(related='aqua_container_id.unit_no', string='Container Number')
    aqua_shipment_id = fields.Many2one(related='aqua_container_id.shipment_id', string='Shipment')

    @api.depends('aqua_container_id')
    def _compute_aqua_supplier_id(self):
        for line in self:
            line.aqua_supplier_id = line.aqua_container_id.partner_id or line.aqua_supplier_id

    @api.depends(
        'product_id', 'aqua_container_id', 'aqua_supplier_id', 'aqua_auto_container_id', 'aqua_auto_product_id',
        'order_id.warehouse_id')
    def _compute_aqua_available(self):
        Container = self.env['aqua.container']
        stocks = {warehouse: Container._get_sellable_stock(warehouse) for warehouse in self.order_id.warehouse_id}
        for line in self:
            stock = stocks.get(line.order_id.warehouse_id, {})
            product, container = line.product_id._origin, line.aqua_container_id._origin
            supplier = line.aqua_supplier_id._origin
            if not product or product == line.aqua_auto_product_id._origin:
                holders = Container.union(stock)
            else:
                holders = Container.union(holder for holder in stock if product in stock[holder])
            line.aqua_available_supplier_ids = holders.partner_id
            if supplier and not container:
                holders = holders.filtered(lambda c: c.partner_id == supplier)
            line.aqua_available_container_ids = holders
            if container and container != line.aqua_auto_container_id._origin:
                sources = [container]
            elif supplier and not container:
                sources = [holder for holder in stock if holder.partner_id == supplier]
            else:
                sources = list(stock)
            line.aqua_available_product_ids = self.env['product.product'].union(
                product for source in sources for product in stock.get(source, {}))

    def _aqua_fill_container(self):
        """Propose the container when only one matches the supplier and the product of the line."""
        self.ensure_one()
        supplier, product = self.aqua_supplier_id._origin, self.product_id._origin
        if self.aqua_container_id or not (supplier or product):
            return
        stock = self.env['aqua.container']._get_sellable_stock(self.order_id.warehouse_id)
        matches = [
            container for container, products in stock.items()
            if (not supplier or container.partner_id == supplier) and (not product or product in products)]
        if len(matches) == 1:
            self.aqua_auto_container_id = False if supplier else matches[0]
            self.aqua_container_id = matches[0]

    @api.onchange('aqua_supplier_id')
    def _onchange_aqua_supplier_id(self):
        supplier = self.aqua_supplier_id._origin
        if self.aqua_container_id and self.aqua_container_id._origin.partner_id != supplier:
            self.aqua_container_id = False
        if not supplier or self.aqua_container_id:
            return
        stock = self.env['aqua.container']._get_sellable_stock(self.order_id.warehouse_id)
        if self.product_id and not any(
                self.product_id._origin in products
                for container, products in stock.items() if container.partner_id == supplier):
            self.product_id = False
        self._aqua_fill_container()

    @api.onchange('aqua_container_id')
    def _onchange_aqua_container_id(self):
        container = self.aqua_container_id._origin
        if not container:
            return
        products = self.env['aqua.container']._get_sellable_stock(self.order_id.warehouse_id).get(container, {})
        if self.product_id and self.product_id._origin not in products:
            self.product_id = False
        if not self.product_id and len(products) == 1:
            self.aqua_auto_product_id = self.product_id = next(iter(products))

    @api.onchange('product_id')
    def _onchange_aqua_product(self):
        product, container = self.product_id._origin, self.aqua_container_id._origin
        if not product:
            return
        if product.type == 'service':
            self.aqua_container_id = self.aqua_supplier_id = False
            return
        stock = self.env['aqua.container']._get_sellable_stock(self.order_id.warehouse_id)
        suppliers = {holder.partner_id for holder, products in stock.items() if product in products}
        if container and product not in stock.get(container, {}):
            self.aqua_container_id = False
            if container == self.aqua_auto_container_id._origin:
                self.aqua_supplier_id = False
        if not self.aqua_container_id and self.aqua_supplier_id._origin not in suppliers:
            self.aqua_supplier_id = False
        self._aqua_fill_container()

    @api.depends('aqua_container_id')
    def _compute_analytic_distribution(self):
        super()._compute_analytic_distribution()
        for line in self:
            if line.aqua_container_id and not line.display_type:
                line.analytic_distribution = line.aqua_container_id.sudo()._get_analytic_distribution()

    def write(self, vals):
        if 'aqua_container_id' in vals:
            changed = self.filtered(
                lambda l: l.state == 'sale' and l.aqua_container_id.id != vals['aqua_container_id'])
            if changed:
                raise UserError(_("The container cannot change after the sales order is confirmed."))
        return super().write(vals)

    def _prepare_procurement_values(self):
        return {**super()._prepare_procurement_values(), 'aqua_container_id': self.aqua_container_id.id}