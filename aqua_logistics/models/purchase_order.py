from odoo import _, api, fields, models
from odoo.exceptions import UserError

TRANSPORT_TYPES = [('sea', 'Sea'), ('land', 'Land'), ('air', 'Air')]
PURCHASE_TYPES = [('local', 'Local Purchases'), ('import', 'Import Purchases')]


class PurchaseOrder(models.Model):
    _inherit = 'purchase.order'

    aqua_purchase_type = fields.Selection(
        PURCHASE_TYPES, string='Purchase Type', required=True, default='import', tracking=True)
    aqua_transport_type = fields.Selection(
        TRANSPORT_TYPES, string='Transport Type', default='sea', tracking=True)
    aqua_shipment_ids = fields.One2many('aqua.shipment', 'purchase_id', 'Shipments')
    aqua_shipment_count = fields.Integer(compute='_compute_aqua_shipment_count')

    aqua_sorting_count = fields.Integer(compute='_compute_aqua_sorting_count')

    def _compute_aqua_sorting_count(self):
        for order in self:
            order.aqua_sorting_count = sum(order.sudo().aqua_shipment_ids.mapped('sorting_count'))

    @api.depends('aqua_shipment_ids')
    def _compute_aqua_shipment_count(self):
        for order in self:
            order.aqua_shipment_count = len(order.aqua_shipment_ids)

    def _aqua_by_shipment(self):
        """Orders received container by container instead of by one receipt."""
        return self.filtered(lambda o: o.aqua_purchase_type == 'import')

    def _create_picking(self):
        # The goods of an import order are received per container.
        return super(PurchaseOrder, self - self._aqua_by_shipment())._create_picking()

    def button_confirm(self):
        for order in self._aqua_by_shipment():
            if not order.aqua_transport_type:
                raise UserError(_("Choose the transport type (sea, land or air) before confirming %s.", order.name))
            order.order_line.product_id._aqua_prepare_for_shipment(order.company_id)
        return super().button_confirm()

    def button_cancel(self):
        for order in self:
            if order.aqua_shipment_ids.filtered(lambda s: s.state != 'draft'):
                raise UserError(_("Purchase order %s has a confirmed shipment and cannot be cancelled.", order.name))
        self.aqua_shipment_ids.unlink()
        return super().button_cancel()

    def action_create_invoice(self, attachment_ids=False):
        """The goods of an import order are billed per container, so every container gets its own cost."""
        orders = self._aqua_by_shipment().filtered(lambda o: o.order_line.filtered(
            lambda l: l.product_id.type == 'consu' and l.uom_id.compare(l.product_qty, l.qty_invoiced) > 0))
        if not orders:
            return super().action_create_invoice(attachment_ids)
        if self - orders:
            raise UserError(_("Create the bills of the import orders separately from the other orders."))
        containers = orders.aqua_shipment_ids.container_ids.filtered(lambda c: c.next_action == 'bill')
        bills = orders.aqua_shipment_ids.container_ids.sudo().bill_ids.filtered(lambda m: m.state != 'cancel')
        if not containers and not bills:
            raise UserError(_("The vendor bill is created after the receipt, with the received quantity."))
        for container in containers:
            container.action_create_bill()
        bills = containers.sudo().bill_ids.filtered(lambda m: m.state != 'cancel') or bills
        if attachment_ids and len(bills) == 1:
            self.env['ir.attachment'].browse(attachment_ids).write({'res_model': 'account.move', 'res_id': bills.id})
        return bills._get_records_action(name=_("Vendor Bills"))

    def action_aqua_create_shipment(self):
        self.ensure_one()
        if self.state != 'purchase':
            raise UserError(_("Confirm the purchase order first."))
        if not self.aqua_shipment_ids:
            self.env['aqua.shipment'].create({'purchase_id': self.id})
        return self.action_aqua_view_shipments()

    def action_aqua_view_shipments(self):
        self.ensure_one()
        return self.aqua_shipment_ids._get_records_action(name=_("Shipment Orders"))

    def action_aqua_view_sortings(self):
        return self.aqua_shipment_ids.action_view_sortings()


class PurchaseOrderLine(models.Model):
    _inherit = 'purchase.order.line'

    def _create_or_update_picking(self):
        by_shipment = self.filtered(lambda l: l.order_id.aqua_purchase_type == 'import')
        return super(PurchaseOrderLine, self - by_shipment)._create_or_update_picking()