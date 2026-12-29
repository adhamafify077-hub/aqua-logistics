from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .purchase_order import PURCHASE_TYPES

PAYMENT_KINDS = [('cash', 'Cash'), ('credit', 'On Credit')]


class AccountMove(models.Model):
    _inherit = 'account.move'

    aqua_container_id = fields.Many2one(
        'aqua.container', 'Goods Container', index='btree_not_null', readonly=True, copy=False,
        help='Set on the vendor bill of the goods of one container.')
    aqua_expense_container_id = fields.Many2one(
        'aqua.container', 'Expense Container', index='btree_not_null',
        domain="[('is_tracked', '=', True)]",
        help='Choose the container to record this bill as one of its expenses.')
    aqua_shipment_id = fields.Many2one(related='aqua_container_id.shipment_id', string='Shipment')
    aqua_consignment_no = fields.Char(related='aqua_container_id.consignment_no', string='Consignment Number')
    aqua_unit_no = fields.Char(related='aqua_container_id.unit_no', string='Container Number')
    aqua_bl_number = fields.Char(related='aqua_container_id.bl_number', string='BL Number')
    aqua_broker_id = fields.Many2one(related='aqua_container_id.broker_id', string='Broker')
    aqua_carrier_id = fields.Many2one(related='aqua_container_id.carrier_id', string='Carrier')
    aqua_arrival_date = fields.Date(related='aqua_container_id.arrival_date')
    aqua_purchase_type = fields.Selection(PURCHASE_TYPES, 'Purchase Type')
    aqua_payment_kind = fields.Selection(PAYMENT_KINDS, 'Payment Kind', default='credit')
    aqua_expense_label = fields.Char('Expense Statement', compute='_compute_aqua_expense_label')
    aqua_container_count = fields.Integer(compute='_compute_aqua_container_count')

    @api.depends('invoice_line_ids.product_id', 'invoice_line_ids.name')
    def _compute_aqua_expense_label(self):
        for move in self:
            lines = move.invoice_line_ids.filtered(lambda l: l.display_type == 'product')
            move.aqua_expense_label = ', '.join(filter(None, (l.product_id.name or l.name for l in lines)))

    def _aqua_get_containers(self):
        return self.aqua_container_id | self.aqua_expense_container_id | self.invoice_line_ids.sudo(
            ).sale_line_ids.aqua_container_id

    @api.depends('aqua_container_id', 'aqua_expense_container_id', 'invoice_line_ids')
    def _compute_aqua_container_count(self):
        for move in self:
            move.aqua_container_count = len(move._aqua_get_containers())

    @api.onchange('aqua_expense_container_id')
    def _onchange_aqua_expense_container_id(self):
        self._aqua_fill_expense_analytic()

    def _aqua_fill_expense_analytic(self):
        for move in self.filtered('aqua_expense_container_id'):
            distribution = move.aqua_expense_container_id._get_analytic_distribution()
            for line in move.invoice_line_ids.filtered(
                    lambda l: l.display_type == 'product' and not l.analytic_distribution):
                line.analytic_distribution = distribution

    def _post(self, soft=True):
        self._aqua_fill_expense_analytic()
        self.filtered(lambda m: m.move_type == 'in_invoice' and not m.aqua_container_id).sudo(
            ).invoice_line_ids.purchase_line_id.order_id.aqua_shipment_ids.container_ids._link_order_bill()
        posted = super()._post(soft)
        # The confirmed bill is the final figure of the charges typed on the container.
        charges = self.env['aqua.container.charge'].sudo().search([
            ('bill_id', 'in', posted.filtered(lambda m: m.state == 'posted').ids)])
        for charge in charges:
            charge.with_context(aqua_from_charge_bill=True).write({
                'amount': abs(charge.bill_id.amount_untaxed_signed), 'partner_id': charge.bill_id.partner_id.id})
        charges.container_id._load_charges()
        return posted

    def button_draft(self):
        charges = self.env['aqua.container.charge'].sudo().search([('bill_id', 'in', self.ids)])
        if charges and self.env['stock.landed.cost.lines'].sudo().search_count([
                ('aqua_expense_line_id', 'in', charges.bill_id.invoice_line_ids.ids), ('cost_id.state', '=', 'done')], limit=1):
            raise UserError(_("These charges are already in the cost of the sorted products, so the bill cannot change."))
        return super().button_draft()

    def _compute_duplicated_ref_ids(self):
        """The containers of one shipment share the supplier invoice number: that is no duplicate."""
        super()._compute_duplicated_ref_ids()
        for move in self.filtered('aqua_container_id'):
            move.duplicated_ref_ids = move.duplicated_ref_ids.filtered(
                lambda m: not m.aqua_container_id or m.aqua_container_id == move.aqua_container_id)

    def action_aqua_view_shipment(self):
        return self.aqua_shipment_id._get_records_action()

    def action_aqua_view_containers(self):
        return self._aqua_get_containers()._get_records_action()