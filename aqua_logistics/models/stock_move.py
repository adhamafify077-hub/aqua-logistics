from odoo import _, api, fields, models


class StockMove(models.Model):
    _inherit = 'stock.move'

    aqua_container_id = fields.Many2one('aqua.container', 'Container', index='btree_not_null')

    # Shown on the container, one row for each sorted product
    aqua_sorting_product_id = fields.Many2one(related='production_id.product_id', string='Product to Sort')
    aqua_sorting_state = fields.Selection(related='production_id.aqua_sorting_state', string='Container Sorting Status')
    aqua_sorting_date = fields.Datetime(related='production_id.date_start', string='Sorting Date')
    aqua_to_sort_qty = fields.Float(related='production_id.product_qty', string='Quantity to Sort')
    aqua_sorted_qty = fields.Float('Sorted Quantity', compute='_compute_aqua_sorted', digits='Product Unit')

    @api.depends('quantity', 'state')
    def _compute_aqua_sorted(self):
        for move in self:
            move.aqua_sorted_qty = move.quantity if move.state == 'done' else 0.0

    # ------------------------------------------------------------ one container per move

    @api.model
    def _prepare_merge_moves_distinct_fields(self):
        return super()._prepare_merge_moves_distinct_fields() + ['aqua_container_id']

    def _aqua_get_reserved_lot(self):
        self.ensure_one()
        return self.aqua_container_id.sudo().lot_ids.filtered(lambda l: l.product_id == self.product_id)[:1]

    def _get_available_quantity(self, location_id, lot_id=None, package_id=None, owner_id=None, strict=False,
                                allow_negative=False):
        if self.aqua_container_id and self.product_id.tracking and not lot_id \
                and not location_id.should_bypass_reservation():
            lot_id = self._aqua_get_reserved_lot()
            if not lot_id:
                return 0.0
        return super()._get_available_quantity(
            location_id, lot_id=lot_id, package_id=package_id, owner_id=owner_id, strict=strict,
            allow_negative=allow_negative)

    def _update_reserved_quantity_vals(self, need, location_id, lot_id=None, package_id=None, owner_id=None,
                                       strict=True):
        if self.aqua_container_id and self.product_id.tracking and not lot_id:
            lot_id = self._aqua_get_reserved_lot()
            if not lot_id:
                return [], 0.0
        return super()._update_reserved_quantity_vals(
            need, location_id, lot_id=lot_id, package_id=package_id, owner_id=owner_id, strict=strict)

    def _action_done(self, cancel_backorder=False):
        moves = super()._action_done(cancel_backorder=cancel_backorder)
        (moves.sudo().move_line_ids.lot_id.aqua_container_id | moves.sudo().aqua_container_id)._refresh_quantities()
        return moves

    def action_scrap(self):
        for move in self:
            container = move.lot_ids.aqua_container_id
            if len(container) == 1:
                move.aqua_container_id = container
                move.origin = move.origin or container.shipment_id.name
        return super().action_scrap()

    def action_aqua_view_container(self):
        return (self.aqua_container_id or self.lot_ids.aqua_container_id)._get_records_action()

    # ------------------------------------------------------------ valuation

    def _set_value(self, recompute_date=None, skip_check=False):
        changed_moves = super()._set_value(recompute_date=recompute_date, skip_check=skip_check)
        if not skip_check:
            self._aqua_set_unsorted_value()
        return changed_moves

    def _aqua_set_unsorted_value(self):
        """Odoo keeps one average cost for a consumable. Give every move of a shipment product the cost of its own
        container, then update the products sorted from the containers whose receipt was valued again."""
        moves = self.filtered(lambda m: m.aqua_container_id and not m.product_id.is_storable and m.state == 'done')
        if not moves:
            return
        costs = {}
        others = self.search([
            ('product_id', 'in', moves.product_id.ids), ('aqua_container_id', '!=', False), ('state', '=', 'done'),
            ('location_id.usage', '!=', 'supplier'), '|', ('is_in', '=', True), ('is_out', '=', True)])
        for move in others:
            key = (move.aqua_container_id, move.product_id)
            if key not in costs:
                costs[key] = key[0]._get_unit_cost(key[1])
            value = move._get_valued_qty(signed=True) * costs[key]
            if move.company_currency_id.compare_amounts(move.value, value):
                move.value = value
        receipts = moves.filtered(lambda m: m.location_id.usage == 'supplier')
        sorted_moves = receipts.aqua_container_id.sudo().sorting_ids.filtered(
            lambda s: s.aqua_sorting_state == 'done' and s.product_id in receipts.product_id
        ).move_finished_ids.filtered(lambda m: m.state == 'done')
        if sorted_moves:
            sorted_moves._set_value()

    def _get_value_from_account_move(self, quantity):
        """A container is valued from its own vendor bill, not from the oldest bill of the order."""
        if not self.aqua_container_id or not self.purchase_line_id:
            return super()._get_value_from_account_move(quantity)
        result = {'value': 0.0, 'quantity': 0.0, 'description': False}
        lines = self.purchase_line_id.invoice_lines.filtered(
            lambda l: l.move_id.state == 'posted' and l.move_id.aqua_container_id == self.aqua_container_id)
        billed_qty = value = 0.0
        for line in lines:
            sign = {'in_invoice': 1, 'in_refund': -1}.get(line.move_type, 0)
            billed_qty += sign * self._get_quantity_from_bill(line, quantity)
            value += sign * self._get_value_from_bill(line)
        if self.product_id.uom_id.compare(billed_qty, 0.0) <= 0:
            return result
        earlier = self.purchase_line_id.move_ids.filtered(lambda m: (
            m != self and m.is_in and m.aqua_container_id == self.aqua_container_id
            and (m.date, m.id) < (self.date, self.id)))
        available = billed_qty - sum(move._get_valued_qty() for move in earlier)
        if self.product_id.uom_id.compare(available, 0.0) <= 0:
            return result
        taken = min(quantity, available)
        result['quantity'] = taken
        result['value'] = value * taken / billed_qty
        result['description'] = _(
            "%(value)s for %(quantity)s %(unit)s from %(bills)s",
            value=self.company_currency_id.format(result['value']), quantity=taken,
            unit=self.product_id.uom_id.name, bills=', '.join(lines.move_id.mapped('display_name')))
        return result

    def _get_value_from_production(self, quantity):
        """The sorted products share the cost of the sorted container by quantity. The cost sits on the
        stock move itself, so landed costs added later still change the unit cost."""
        sorting = self.production_id
        if not sorting.aqua_container_id:
            return super()._get_value_from_production(quantity)
        outputs = sorting.move_finished_ids.filtered(lambda m: m.state == 'done' and m.is_in)
        total_qty = sum(move._get_valued_qty() for move in outputs | self)
        sorted_qty = sorting.uom_id._compute_quantity(sorting.product_qty, sorting.product_id.uom_id)
        total_cost = sorting.aqua_container_id._get_unit_cost(sorting.product_id) * sorted_qty \
            + sorting.workorder_ids._cal_cost()
        value = total_cost * quantity / total_qty if total_qty else 0.0
        return {
            'value': value,
            'quantity': quantity,
            'description': _(
                "%(value)s for %(quantity)s %(unit)s from sorting %(sorting)s",
                value=self.company_currency_id.format(value), quantity=quantity,
                unit=self.product_id.uom_id.name, sorting=sorting.name),
        }


class StockMoveLine(models.Model):
    _inherit = 'stock.move.line'

    @api.model_create_multi
    def create(self, vals_list):
        lines = super().create(vals_list)
        for line in lines.filtered(lambda l: (
            not l.lot_id and not l.lot_name and l.move_id.aqua_container_id
            and l.product_id.tracking and l.location_id.usage in ('supplier', 'production')
        )):
            line.lot_id = line.move_id.aqua_container_id._get_lot(line.product_id)
        return lines


class StockRule(models.Model):
    _inherit = 'stock.rule'

    def _get_custom_move_fields(self):
        return super()._get_custom_move_fields() + ['aqua_container_id']