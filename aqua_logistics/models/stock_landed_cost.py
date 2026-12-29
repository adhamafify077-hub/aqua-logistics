from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.fields import Command


class StockLandedCost(models.Model):
    _inherit = 'stock.landed.cost'

    target_model = fields.Selection(selection_add=[('manufacturing', 'Sorting Orders')])
    aqua_container_count = fields.Integer(compute='_compute_aqua_container_count')

    @api.depends('mrp_production_ids')
    def _compute_aqua_container_count(self):
        for cost in self:
            cost.aqua_container_count = len(cost.sudo().mrp_production_ids.aqua_container_id)

    @api.model
    def _aqua_get_expense_lines(self, containers):
        """Posted expense lines of the containers, not used in another landed cost."""
        lines = self.env['account.move.line'].sudo().search([
            ('move_id.aqua_expense_container_id', 'in', containers.ids),
            ('move_id.state', '=', 'posted'),
            ('move_id.move_type', 'in', ('in_invoice', 'in_refund')),
            ('display_type', '=', 'product'),
            ('product_id', '!=', False),
        ])
        used = self.env['stock.landed.cost.lines'].sudo().search([
            ('aqua_expense_line_id', 'in', lines.ids), ('cost_id.state', '!=', 'cancel')]).aqua_expense_line_id
        return lines - used

    def action_aqua_load_expenses(self):
        self.ensure_one()
        if self.state != 'draft':
            raise UserError(_("Only a draft landed cost can load expenses."))
        self._aqua_load_expense_lines(self._aqua_get_expense_lines(self.mrp_production_ids.aqua_container_id))
        return True

    def _aqua_load_expense_lines(self, lines):
        self.ensure_one()
        self.write({'cost_lines': [Command.create({
            'product_id': line.product_id.id,
            'name': line.product_id.name,
            'account_id': line.account_id.id,
            'price_unit': line.balance,
            'split_method': line.product_id.split_method_landed_cost or 'by_quantity',
            'aqua_expense_line_id': line.id,
        }) for line in lines]})
        if self.cost_lines:
            self.compute_landed_cost()

    def button_validate(self):
        for cost in self.filtered(lambda c: c.mrp_production_ids.aqua_container_id and c.cost_lines):
            if not cost.valuation_adjustment_lines:
                cost.compute_landed_cost()
            # Freeze what was in stock and what was sold when the cost was added.
            delivered = cost._aqua_get_delivered_quantities()
            for line in cost.valuation_adjustment_lines:
                line.aqua_remaining_qty = line.move_id.remaining_qty
                line.aqua_delivered_qty = delivered.get(line.move_id, 0.0)
        return super().button_validate()

    def _aqua_get_delivered_quantities(self):
        """Quantity delivered to customers, by sorted move. Odoo updates the cost of sales of the invoices with
        the new unit cost and takes the difference from the stock account, so the share of the delivered goods
        must enter that account too. Damaged goods are left out: their entry does not change."""
        self.ensure_one()
        result = {}
        left = {}
        for move in self.valuation_adjustment_lines.move_id.sorted('id'):
            key = (move.aqua_container_id, move.product_id)
            if key not in left:
                delivered = 0.0
                for line in self.env['stock.move.line'].sudo().search([
                    ('lot_id', 'in', move.lot_ids.ids), ('product_id', '=', move.product_id.id), ('state', '=', 'done'),
                    '|', ('location_id.usage', '=', 'customer'), ('location_dest_id.usage', '=', 'customer'),
                ]):
                    sign = 1 if line.location_dest_id.usage == 'customer' else -1
                    delivered += sign * line.quantity_product_uom
                left[key] = max(delivered, 0.0)
            result[move] = min(left[key], move._get_valued_qty() - move.remaining_qty)
            left[key] -= result[move]
        return result
    def action_aqua_view_containers(self):
        return self.mrp_production_ids.aqua_container_id._get_records_action()


class StockLandedCostLines(models.Model):
    _inherit = 'stock.landed.cost.lines'

    aqua_expense_line_id = fields.Many2one(
        'account.move.line', 'Expense Line', readonly=True, copy=False, index='btree_not_null')
    aqua_vendor_bill_id = fields.Many2one(related='aqua_expense_line_id.move_id', string='Vendor Bill')


class StockValuationAdjustmentLines(models.Model):
    _inherit = 'stock.valuation.adjustment.lines'

    aqua_remaining_qty = fields.Float('Quantity in Stock', readonly=True, digits='Product Unit')
    aqua_delivered_qty = fields.Float('Delivered Quantity', readonly=True, digits='Product Unit')
    aqua_unit_before = fields.Monetary('Unit Cost Before', compute='_compute_aqua_costs')
    aqua_unit_after = fields.Monetary('Unit Cost After', compute='_compute_aqua_costs')
    aqua_left_qty = fields.Float('Remaining', compute='_compute_aqua_costs', digits='Product Unit')
    aqua_sold_qty = fields.Float('Sold Share', compute='_compute_aqua_costs', digits='Product Unit')
    aqua_to_stock = fields.Monetary('To Stock', compute='_compute_aqua_costs')
    aqua_to_cogs = fields.Monetary('To Cost of Sales', compute='_compute_aqua_costs')

    @api.depends('quantity', 'former_cost', 'additional_landed_cost', 'aqua_remaining_qty', 'cost_id.state',
                 'cost_id.valuation_adjustment_lines.additional_landed_cost')
    def _compute_aqua_costs(self):
        for line in self:
            quantity = line.quantity
            # The unit cost of a product includes every cost line of this landed cost.
            siblings = line.cost_id.valuation_adjustment_lines.filtered(lambda l: l.move_id == line.move_id)
            added = sum(siblings.mapped('additional_landed_cost'))
            line.aqua_unit_before = line.former_cost / quantity if quantity else 0.0
            line.aqua_unit_after = (line.former_cost + added) / quantity if quantity else 0.0
            done = line.cost_id.state == 'done'
            left = line.aqua_remaining_qty if done else line.move_id.remaining_qty
            line.aqua_left_qty = left
            line.aqua_sold_qty = quantity - left
            line.aqua_to_stock = line.additional_landed_cost * left / quantity if quantity else 0.0
            line.aqua_to_cogs = line.additional_landed_cost - line.aqua_to_stock

    def _create_accounting_entries(self, remaining_qty):
        return super()._create_accounting_entries(remaining_qty + self.aqua_delivered_qty)
