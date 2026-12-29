from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.fields import Command
from odoo.tools import clean_context, formatLang


class MrpProduction(models.Model):
    """Sorting a container is a manufacturing order: the shipment product is consumed and every grade or
    size is a by-product carrying the consignment number of the container."""
    _inherit = 'mrp.production'
    _description = 'Sorting Order'

    # The manufacturing order keeps its own fields and workflow, only the wording is the one of sorting.
    name = fields.Char(string='Sorting Reference')
    product_id = fields.Many2one(string='Product to Sort')
    product_qty = fields.Float(string='Quantity to Sort')
    qty_producing = fields.Float(string='Sorting Quantity')
    bom_id = fields.Many2one(string='Sorting List')
    state = fields.Selection(string='Sorting Status', selection_add=[
        ('draft', 'Draft'), ('confirmed', 'Ready for Sorting'), ('progress', 'Sorting In Progress'),
        ('to_close', 'To Close'), ('done', 'Sorted'), ('cancel', 'Cancelled')])

    aqua_container_id = fields.Many2one(
        'aqua.container', 'Container', index='btree_not_null', ondelete='restrict', tracking=True,
        domain="[('is_received', '=', True), ('is_sold_out', '=', False), ('company_id', '=', company_id)]")
    aqua_container_code = fields.Char(related='aqua_container_id.name')
    aqua_shipment_id = fields.Many2one(related='aqua_container_id.shipment_id', store=True)
    aqua_purchase_id = fields.Many2one(related='aqua_container_id.purchase_id', string='Purchase Order')
    aqua_partner_id = fields.Many2one(related='aqua_container_id.partner_id', string='Supplier')
    aqua_sorting_state = fields.Selection([
        ('draft', 'Draft'), ('ready', 'Ready to Sort'), ('done', 'Sorted'), ('cancel', 'Cancelled'),
    ], 'Container Sorting Status', compute='_compute_aqua_sorting_state', store=True)
    aqua_product_ids = fields.Many2many(
        'product.product', string='Container Products', compute='_compute_aqua_product_ids')
    aqua_total_planned = fields.Float(compute='_compute_aqua_totals', digits='Product Unit')
    aqua_difference = fields.Float(compute='_compute_aqua_totals', digits='Product Unit')
    aqua_output_count = fields.Integer(compute='_compute_aqua_counts')
    aqua_landed_cost_ids = fields.Many2many(
        'stock.landed.cost', 'mrp_production_stock_landed_cost_rel', 'mrp_production_id', 'stock_landed_cost_id',
        'Landed Costs', copy=False, groups='stock.group_stock_manager')
    aqua_landed_cost_count = fields.Integer(compute='_compute_aqua_counts')

    # ------------------------------------------------------------ computes

    @api.depends('aqua_container_id')
    def _compute_product_qty(self):
        """The quantity to sort is what is left in the container, and not one unit or the size of the list."""
        sortings = self.filtered(lambda p: p.aqua_container_id and p.product_id and p.state == 'draft')
        super(MrpProduction, self - sortings)._compute_product_qty()
        for sorting in sortings:
            quantity = sorting.aqua_container_id._get_quantity_to_sort(sorting.product_id, excluded=sorting._origin)
            sorting.product_qty = quantity if quantity > 0 else sorting.product_qty or 1.0

    @api.depends('state', 'unbuild_ids.state', 'aqua_container_id')
    def _compute_aqua_sorting_state(self):
        for production in self:
            if not production.aqua_container_id:
                production.aqua_sorting_state = False
            elif production.state == 'cancel' or 'done' in production.unbuild_ids.mapped('state'):
                production.aqua_sorting_state = 'cancel'
            elif production.state in ('draft', 'done'):
                production.aqua_sorting_state = production.state
            else:
                production.aqua_sorting_state = 'ready'

    @api.depends('move_byproduct_ids', 'move_finished_ids.product_uom_qty', 'move_finished_ids.uom_id', 'product_qty', 'uom_id')
    def _compute_aqua_totals(self):
        for production in self:
            production.aqua_total_planned = sum(
                move.uom_id._compute_quantity(move.product_uom_qty, production.uom_id)
                if move.uom_id and production.uom_id else move.product_uom_qty
                for move in production.move_byproduct_ids)
            production.aqua_difference = production.product_qty - production.aqua_total_planned

    @api.depends('aqua_container_id')
    def _compute_aqua_product_ids(self):
        for production in self:
            production.aqua_product_ids = production.aqua_container_id.line_ids.product_id

    def _compute_aqua_counts(self):
        for production in self:
            production.aqua_output_count = len(production.move_byproduct_ids.filtered(lambda m: m.state == 'done'))
            production.aqua_landed_cost_count = len(
                production.sudo().aqua_landed_cost_ids.filtered(lambda c: c.state != 'cancel'))

    @api.depends('state', 'aqua_container_id')
    def _compute_validate_button_style(self):
        super()._compute_validate_button_style()
        for production in self:
            if production.aqua_container_id and production.validate_button_style == 'secondary':
                production.validate_button_style = 'primary'

    @api.depends('state', 'aqua_container_id')
    def _get_produced_qty(self):
        super()._get_produced_qty()
        # The sorted container is replaced by its grades, nothing is produced under the shipment product.
        for production in self.filtered('aqua_container_id'):
            production.qty_produced = production.product_qty if production.state == 'done' else 0.0

    @api.depends('aqua_container_id')
    def _compute_move_finished_ids(self):
        """The products typed by the user stay on the draft order; a sorting list only proposes its own."""
        sortings = self.filtered(lambda p: p.aqua_container_id and p.state == 'draft')
        super(MrpProduction, self - sortings)._compute_move_finished_ids()
        for sorting in sortings:
            stale = sorting.move_finished_ids.filtered(lambda m: (
                m.product_id == sorting.product_id or m.byproduct_id and m.byproduct_id.bom_id != sorting.bom_id))
            commands = [Command.delete(move.id) for move in stale if move._origin]
            sorting.move_finished_ids -= stale.filtered(lambda m: not m._origin)
            if sorting.bom_id and not (sorting.move_finished_ids - stale).byproduct_id:
                commands += [Command.create(vals) for vals in sorting._get_moves_finished_values()]
            if commands:
                sorting.move_finished_ids = commands

    def _get_moves_finished_values(self):
        sortings = self.filtered('aqua_container_id')
        moves = super()._get_moves_finished_values()
        products = {sorting.id: sorting.product_id.id for sorting in sortings}
        return [vals for vals in moves if products.get(vals['production_id']) != vals['product_id']]

    @api.onchange('aqua_container_id')
    def _onchange_aqua_container_id(self):
        container = self.aqua_container_id
        if container and self.state == 'draft':
            vals = container._prepare_sorting_vals()
            if vals:
                self.update({name: value for name, value in vals.items() if name != 'aqua_container_id'})
            if not container.sudo().bill_ids.filtered(lambda m: m.state == 'posted') and not container._get_unlinked_bills():
                return {'warning': {
                    'title': _("Vendor Bill"),
                    'message': _("Confirm the vendor bill first, so its cost moves to the sorted products.")}}

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('aqua_container_id') and vals.get('move_byproduct_ids'):
                vals['move_finished_ids'] = vals.pop('move_byproduct_ids')
        return super().create(vals_list)

    # ------------------------------------------------------------ workflow

    def _aqua_check_sorting(self, field_name):
        self.ensure_one()
        moves = self.move_byproduct_ids.filtered(lambda m: m.state != 'cancel')
        self.aqua_container_id._link_order_bill()
        if not self.aqua_container_id.sudo().bill_ids.filtered(lambda m: m.state == 'posted'):
            raise UserError(_("Confirm the vendor bill first, so its cost moves to the sorted products."))
        if not moves:
            raise UserError(_("Add the sorted products and their quantities first."))
        if any(move[field_name] <= 0 for move in moves):
            raise UserError(_("Enter a quantity for every sorted product."))
        if len(moves.product_id) != len(moves):
            raise UserError(_("Each sorted product can appear only once."))
        total = sum(move.uom_id._compute_quantity(move[field_name], self.uom_id) for move in moves)
        if self.uom_id.compare(total, self.product_qty):
            raise UserError(_(
                "The sorted quantities total %(total)s, but the quantity to sort is %(quantity)s.",
                total=formatLang(self.env, total, dp='Product Unit'),
                quantity=formatLang(self.env, self.product_qty, dp='Product Unit')))

    def _aqua_check_available(self):
        self.ensure_one()
        available = self.aqua_container_id._get_quantity_to_sort(self.product_id, states=('ready',), excluded=self)
        needed = self.uom_id._compute_quantity(self.product_qty, self.product_id.uom_id)
        if self.product_id.uom_id.compare(available, needed) < 0:
            raise UserError(_(
                "Only %(available)s of %(product)s is left to sort in %(container)s.",
                available=formatLang(self.env, available, dp='Product Unit'), product=self.product_id.display_name,
                container=self.aqua_container_id.consignment_no))

    def _aqua_prepare_moves(self):
        """One component (the shipment product, a consumable) and the by-products on the lot of the container."""
        self.ensure_one()
        container = self.aqua_container_id
        self.move_byproduct_ids.product_id._aqua_prepare_for_consignment(self.company_id)
        self.move_raw_ids.unlink()
        self.move_finished_ids.filtered(lambda m: m.product_id == self.product_id).unlink()
        self.env['stock.move'].create({
            **self._get_move_raw_values(self.product_id, self.product_qty, self.uom_id),
            'aqua_container_id': container.id,
        })
        self.move_finished_ids.write({
            'aqua_container_id': container.id, 'location_dest_id': self.location_dest_id.id})

    def action_confirm(self):
        sortings = self.filtered(lambda p: p.aqua_container_id and p.state == 'draft')
        for sorting in sortings:
            sorting._aqua_check_sorting('product_uom_qty')
            sorting._aqua_check_available()
            sorting._aqua_prepare_moves()
        result = super().action_confirm()
        sortings.action_assign()
        return result

    def _aqua_fill_done_quantities(self):
        self.ensure_one()
        container = self.aqua_container_id
        for move in self.move_byproduct_ids:
            if move.uom_id.is_zero(move.quantity):
                move.quantity = move.product_uom_qty
            move.move_line_ids.lot_id = container._get_lot(move.product_id)
        self._aqua_check_sorting('quantity')
        raw = self.move_raw_ids
        if raw.uom_id.compare(raw.quantity, self.product_qty):
            raw._action_assign()
        if raw.uom_id.compare(raw.quantity, self.product_qty):
            raise UserError(_(
                "The full quantity of %(product)s is no longer available in %(container)s.",
                product=self.product_id.display_name, container=container.consignment_no))
        self.qty_producing = self.product_qty
        # The cost is shared by quantity; the last product takes the rounding.
        moves = self.move_byproduct_ids
        left = 100.0
        for move in moves[:-1]:
            quantity = move.uom_id._compute_quantity(move.quantity, self.uom_id)
            move.cost_share = round(100.0 * quantity / self.product_qty, 2)
            left -= move.cost_share
        moves[-1:].cost_share = max(round(left, 2), 0.0)

    def button_mark_done(self):
        sortings = self.filtered(lambda p: p.aqua_container_id and p.state not in ('draft', 'done', 'cancel'))
        for sorting in sortings:
            sorting._aqua_fill_done_quantities()
        production = self.with_context(skip_consumption=True) if sortings else self
        result = super(MrpProduction, production).button_mark_done()
        sortings.aqua_container_id._refresh_quantities()
        sortings.aqua_container_id._load_charges()
        return result

    def action_aqua_reverse(self):
        """Unbuild the order: the container is back in stock as it was received."""
        for sorting in self.filtered(lambda p: p.aqua_sorting_state == 'done'):
            self.env['mrp.unbuild'].create({
                'mo_id': sorting.id,
                'product_id': sorting.product_id.id,
                'product_qty': sorting.product_qty,
                'uom_id': sorting.uom_id.id,
                'company_id': sorting.company_id.id,
                'location_id': sorting.location_dest_id.id,
                'location_dest_id': sorting.location_src_id.id,
            }).action_unbuild()
        return True

    def _aqua_check_not_sorting(self):
        if self.aqua_container_id:
            raise UserError(_("Use Reverse Sorting to undo the sorting of a container."))

    def action_reset_to_progress(self):
        self._aqua_check_not_sorting()
        return super().action_reset_to_progress()

    def action_reset_to_draft(self):
        self._aqua_check_not_sorting()
        return super().action_reset_to_draft()

    @api.model
    def _aqua_rename_app(self):
        # The source text goes last: without English installed, Odoo writes it along with the other language.
        languages = [code for code, _name in self.env['res.lang'].get_installed() if code != 'en_US']
        for code in [*languages, 'en_US']:
            env = self.with_context(lang=code).env
            for xmlid, name in (
                ('mrp.menu_mrp_root', env._("Product Sorting")),
                ('mrp.menu_mrp_manufacturing', env._("Sorting Operations")),
                ('mrp.menu_mrp_production_action', env._("Sorting Orders")),
                ('mrp.menu_mrp_reporting', env._("Sorting History")),
                ('mrp.mrp_production_action', env._("Sorting Orders")),
            ):
                env.ref(xmlid).name = name
            env.flush_all()

    # ------------------------------------------------------------ buttons

    def action_aqua_print(self):
        return self.env.ref('aqua_logistics.action_report_sorting').report_action(self)

    def action_aqua_view_finished(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _("Sorted Products"),
            'res_model': 'stock.move.line',
            'view_mode': 'list,form',
            'domain': [('move_id', 'in', self.move_byproduct_ids.ids)],
        }

    def action_aqua_view_shipment(self):
        return self.aqua_shipment_id._get_records_action()

    def action_aqua_view_purchase(self):
        return self.aqua_purchase_id._get_records_action()

    def action_aqua_view_container(self):
        return self.aqua_container_id._get_records_action()

    def action_aqua_view_landed_costs(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('stock_landed_costs.action_stock_landed_cost')
        action['domain'] = [('mrp_production_ids', 'in', self.ids)]
        action['context'] = {
            'default_target_model': 'manufacturing', 'default_mrp_production_ids': [Command.set(self.ids)]}
        return action

    def action_aqua_create_landed_cost(self):
        """New landed cost with the expense bills of the container that were not used yet."""
        self.ensure_one()
        cost = self.env['stock.landed.cost'].with_company(self.company_id).create({
            'target_model': 'manufacturing',
            'mrp_production_ids': [Command.set(self.ids)],
        })
        cost.action_aqua_load_expenses()
        return cost._get_records_action()


class MrpUnbuild(models.Model):
    _inherit = 'mrp.unbuild'

    def action_unbuild(self):
        self.ensure_one()
        sorting = self.mo_id
        if not sorting.aqua_container_id:
            return super().action_unbuild()
        self = self.with_env(self.env(context=clean_context(self.env.context)))  # noqa: PLW0642
        container = sorting.aqua_container_id
        if sorting.aqua_sorting_state != 'done':
            raise UserError(_("Only an executed sorting can be reversed."))
        if sorting.sudo().aqua_landed_cost_ids.filtered(lambda c: c.state == 'done'):
            raise UserError(_("This sorting has validated landed costs and cannot be reversed."))
        if sorting.uom_id.compare(self.uom_id._compute_quantity(self.product_qty, sorting.uom_id), sorting.product_qty):
            raise UserError(_("A sorting is reversed as a whole."))
        for move in sorting.move_byproduct_ids.filtered(lambda m: m.state == 'done'):
            available = container._get_available_by_container(
                move.product_id, location=move.location_dest_id).get(container, 0.0)
            needed = move.uom_id._compute_quantity(move.quantity, move.product_id.uom_id)
            if move.product_id.uom_id.compare(available, needed) < 0:
                raise UserError(_(
                    "%s was already moved, damaged or sold, so the sorting cannot be reversed.",
                    move.product_id.display_name))
        self.location_id = sorting.location_dest_id
        self.location_dest_id = sorting.location_src_id
        for moves in (self._generate_consume_moves(), self._generate_produce_moves()):
            moves.aqua_container_id = container
            moves._action_confirm(merge=False)
            for move in moves:
                move.move_line_ids.unlink()
                self.env['stock.move.line'].create({
                    'move_id': move.id,
                    'product_id': move.product_id.id,
                    'uom_id': move.uom_id.id,
                    'quantity': move.product_uom_qty,
                    'lot_id': container._get_lot(move.product_id).id if move.product_id.tracking else False,
                    'location_id': move.location_id.id,
                    'location_dest_id': move.location_dest_id.id,
                })
            moves.picked = True
            moves._action_done()
        self.state = 'done'
        container._refresh_quantities()
        sorting.message_post(body=_("Sorting reversed: the products are back in the container as received."))
        return True