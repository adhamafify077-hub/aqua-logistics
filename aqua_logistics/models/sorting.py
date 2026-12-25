from odoo import _, api, Command, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools.float_utils import float_compare


class AquaLogisticsSorting(models.Model):
    _name = 'aqua.logistics.sorting'
    _description = 'Aqua Logistics Sorting Order'
    _order = 'id desc'

    name = fields.Char(
        string='Sorting Reference', required=True, copy=False, readonly=True,
        default=lambda self: _('New'),
    )
    unit_id = fields.Many2one(
        'aqua.logistics.unit', string='Transport Unit', required=True,
        ondelete='restrict', index=True,
    )
    shipment_id = fields.Many2one(
        related='unit_id.shipment_id', store=True, readonly=True,
    )
    purchase_order_id = fields.Many2one(
        related='unit_id.purchase_order_id', store=True, readonly=True,
    )
    company_id = fields.Many2one(
        related='unit_id.company_id', store=True, readonly=True,
    )
    source_line_id = fields.Many2one(
        'aqua.logistics.unit.line', string='Received Product', required=True,
        ondelete='restrict',
        domain="[('unit_id', '=', unit_id)]",
    )
    source_product_id = fields.Many2one(
        related='source_line_id.product_id', string='Source Product',
        readonly=True,
    )
    source_quantity = fields.Float(
        string='Quantity to Sort', required=True, default=0.0,
    )
    source_uom_id = fields.Many2one(
        related='source_line_id.product_uom_id', string='Unit of Measure',
        readonly=True,
    )
    state = fields.Selection([
        ('draft', 'Draft'),
        ('consuming', 'Waiting for Source Transfer'),
        ('output', 'Waiting for Sorted Products'),
        ('done', 'Sorted'),
    ], default='draft', required=True, copy=False, readonly=True)
    line_ids = fields.One2many(
        'aqua.logistics.sorting.line', 'sorting_id', string='Sorted Products',
        copy=True,
    )
    input_picking_id = fields.Many2one(
        'stock.picking', string='Source Transfer', copy=False, readonly=True,
    )
    input_picking_ids = fields.One2many(
        'stock.picking', 'aqua_sorting_order_id', string='Source Transfers',
        domain=[('aqua_sorting_phase', '=', 'input')], readonly=True,
    )
    output_picking_id = fields.Many2one(
        'stock.picking', string='Sorted Products Receipt', copy=False,
        readonly=True,
    )
    output_picking_ids = fields.One2many(
        'stock.picking', 'aqua_sorting_order_id',
        string='Sorted Product Receipts',
        domain=[('aqua_sorting_phase', '=', 'output')], readonly=True,
    )
    landed_cost_ids = fields.One2many(
        'stock.landed.cost', 'aqua_sorting_order_id', string='Landed Costs',
        readonly=True,
    )
    sales_location_id = fields.Many2one(
        'stock.location', string='Sales Warehouse Location',
        domain="[('usage', '=', 'internal'), ('company_id', '=', company_id)]",
        check_company=True,
    )
    sales_transfer_id = fields.Many2one(
        'stock.picking', string='Sales Warehouse Transfer',
        copy=False, readonly=True,
    )
    sales_transfer_ids = fields.One2many(
        'stock.picking', 'aqua_sorting_order_id',
        string='All Sales Warehouse Transfers',
        domain=[('aqua_sorting_phase', '=', 'transfer')], readonly=True,
    )

    _sql_constraints = [
        (
            'unit_source_unique',
            'unique(unit_id, source_line_id)',
            'A source product can only have one sorting order per transport unit.',
        ),
        (
            'source_quantity_positive',
            'CHECK(source_quantity > 0)',
            'The quantity to sort must be greater than zero.',
        ),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', _('New')) == _('New'):
                vals['name'] = self.env['ir.sequence'].next_by_code(
                    'aqua.logistics.sorting',
                ) or _('New')
        return super().create(vals_list)

    def action_start_sorting(self):
        self.ensure_one()
        if self.state != 'draft':
            raise UserError(_('Only draft sorting orders can be started.'))
        if not self.unit_id.receipt_picking_ids or any(
            picking.state != 'done' for picking in self.unit_id.receipt_picking_ids
        ):
            raise UserError(_('Validate all transport-unit receipts before sorting.'))
        if not self.unit_id.vendor_bill_id:
            raise UserError(_('Create the transport unit vendor bill before sorting.'))
        if self.unit_id.vendor_bill_id.state == 'cancel':
            raise UserError(_('The transport unit vendor bill is cancelled.'))
        if not self.line_ids:
            raise ValidationError(_('Add at least one sorted product.'))

        received_quantity = 0.0
        for move in self.unit_id.receipt_picking_ids.move_ids.filtered(
            lambda stock_move: (
                stock_move.state == 'done'
                and stock_move.aqua_logistics_unit_line_id == self.source_line_id
            ),
        ):
            received_quantity += move.product_uom._compute_quantity(
                move.quantity, self.source_line_id.product_uom_id,
            )
        if float_compare(
            self.source_quantity, received_quantity,
            precision_rounding=self.source_line_id.product_uom_id.rounding,
        ) > 0:
            raise ValidationError(_(
                'The quantity to sort (%(quantity)s) exceeds the received amount '
                '(%(received)s).',
                quantity=self.source_quantity,
                received=received_quantity,
            ))

        allocated_cost_share = sum(self.line_ids.mapped('cost_share'))
        if float_compare(allocated_cost_share, 100.0, precision_rounding=0.01):
            raise ValidationError(
                _('Sorted product cost shares must total exactly 100%.')
            )
        if any(line.product_id.detailed_type != 'product' for line in self.line_ids):
            raise ValidationError(
                _('Sorted products must be storable products.')
            )
        if any(
            line.product_id.cost_method not in ('fifo', 'average')
            for line in self.line_ids
        ):
            raise ValidationError(_(
                'Sorted products must use FIFO or AVCO costing so Odoo can value '
                'the output transfers and apply landed costs.'
            ))

        order = self.purchase_order_id
        warehouse = order.picking_type_id.warehouse_id
        if not warehouse or not warehouse.int_type_id:
            raise UserError(
                _('Configure an internal transfer type on the purchase warehouse.')
            )
        source_location = self.unit_id.receipt_picking_ids.filtered(
            lambda picking: picking.state == 'done',
        )[:1].location_dest_id
        production_location = self.env.ref('aqua_logistics.location_sorting')
        picking = self.env['stock.picking'].create({
            'picking_type_id': warehouse.int_type_id.id,
            'location_id': source_location.id,
            'location_dest_id': production_location.id,
            'company_id': self.company_id.id,
            'origin': '%s - %s' % (self.name, self.unit_id.name),
            'aqua_sorting_order_id': self.id,
            'aqua_sorting_phase': 'input',
        })
        quantity, uom = self.source_line_id.product_uom_id._adjust_uom_quantities(
            self.source_quantity, self.source_product_id.uom_id,
        )
        move = self.env['stock.move'].create({
            'name': self.source_product_id.display_name,
            'product_id': self.source_product_id.id,
            'product_uom_qty': quantity,
            'product_uom': uom.id,
            'location_id': source_location.id,
            'location_dest_id': production_location.id,
            'picking_id': picking.id,
            'picking_type_id': warehouse.int_type_id.id,
            'company_id': self.company_id.id,
            'origin': picking.origin,
            'aqua_sorting_order_id': self.id,
        })
        move._action_confirm()
        move._action_assign()
        self.write({
            'input_picking_id': picking.id,
            'state': 'consuming',
        })
        return self.action_view_input_transfer()

    def action_view_input_transfer(self):
        self.ensure_one()
        if not self.input_picking_ids:
            raise UserError(_('No source transfer has been created.'))
        return self._get_picking_action(self.input_picking_ids)

    def action_create_sorted_receipt(self):
        self.ensure_one()
        if self.state != 'consuming':
            raise UserError(_('The sorting order is not waiting for source transfer.'))
        if not self.input_picking_ids or any(
            picking.state not in ('done', 'cancel') for picking in self.input_picking_ids
        ):
            raise UserError(_('Complete all source transfers before creating output.'))
        if any(picking.state == 'cancel' for picking in self.input_picking_ids):
            raise UserError(_('A source transfer was cancelled; sorting cannot continue.'))

        input_moves = self.input_picking_ids.move_ids.filtered(
            lambda move: move.state == 'done',
        )
        consumed_cost = -sum(
            input_moves.stock_valuation_layer_ids.mapped('value'),
        )
        if consumed_cost <= 0:
            raise UserError(_(
                'Odoo did not record a positive stock valuation for the consumed '
                'source product. Check the product category valuation settings.'
            ))

        order = self.purchase_order_id
        warehouse = order.picking_type_id.warehouse_id
        production_location = self.env.ref('aqua_logistics.location_sorting')
        destination_location = self.input_picking_id.location_id
        picking = self.env['stock.picking'].create({
            'picking_type_id': warehouse.int_type_id.id,
            'location_id': production_location.id,
            'location_dest_id': destination_location.id,
            'company_id': self.company_id.id,
            'origin': '%s - %s' % (self.name, self.unit_id.name),
            'aqua_sorting_order_id': self.id,
            'aqua_sorting_phase': 'output',
        })
        move_values = []
        for line in self.line_ids:
            line_cost = consumed_cost * line.cost_share / 100.0
            move_values.append({
                'name': line.product_id.display_name,
                'product_id': line.product_id.id,
                'product_uom_qty': line.quantity,
                'product_uom': line.product_uom_id.id,
                'location_id': production_location.id,
                'location_dest_id': destination_location.id,
                'picking_id': picking.id,
                'picking_type_id': warehouse.int_type_id.id,
                'company_id': self.company_id.id,
                'origin': picking.origin,
                'price_unit': line_cost / line.quantity,
                'aqua_sorting_order_id': self.id,
                'aqua_sorting_line_id': line.id,
            })
        moves = self.env['stock.move'].create(move_values)
        moves._action_confirm()
        moves._action_assign()
        self.write({
            'output_picking_id': picking.id,
            'state': 'output',
        })
        return self.action_view_output_transfer()

    def action_view_output_transfer(self):
        self.ensure_one()
        if not self.output_picking_ids:
            raise UserError(_('No sorted products receipt has been created.'))
        return self._get_picking_action(self.output_picking_ids)

    def action_create_sales_transfer(self):
        self.ensure_one()
        if self.state != 'done' or not self.output_picking_ids:
            raise UserError(_('Complete sorting before transferring products for sale.'))
        if self.sales_transfer_id:
            return self.action_view_sales_transfer()
        if not self.sales_location_id:
            raise ValidationError(_('Select the destination sales warehouse location.'))
        source_location = self.output_picking_id.location_dest_id
        if source_location == self.sales_location_id:
            raise ValidationError(_(
                'The sales warehouse location must differ from the current location.'
            ))
        order = self.purchase_order_id
        picking_type = order.picking_type_id.warehouse_id.int_type_id
        picking = self.env['stock.picking'].create({
            'picking_type_id': picking_type.id,
            'location_id': source_location.id,
            'location_dest_id': self.sales_location_id.id,
            'company_id': self.company_id.id,
            'origin': '%s - %s' % (self.name, self.unit_id.name),
            'aqua_sorting_order_id': self.id,
            'aqua_sorting_phase': 'transfer',
        })
        move_values = []
        for output_move in self.output_picking_ids.move_ids.filtered(
            lambda move: move.state == 'done',
        ):
            quantity = output_move.product_uom._compute_quantity(
                output_move.quantity, output_move.product_id.uom_id,
            )
            if quantity:
                move_values.append({
                    'name': output_move.product_id.display_name,
                    'product_id': output_move.product_id.id,
                    'product_uom_qty': quantity,
                    'product_uom': output_move.product_id.uom_id.id,
                    'location_id': source_location.id,
                    'location_dest_id': self.sales_location_id.id,
                    'picking_id': picking.id,
                    'picking_type_id': picking_type.id,
                    'company_id': self.company_id.id,
                    'origin': picking.origin,
                    'aqua_sorting_order_id': self.id,
                })
        if not move_values:
            raise ValidationError(_('There are no received sorted products to transfer.'))
        moves = self.env['stock.move'].create(move_values)
        moves._action_confirm()
        moves._action_assign()
        self.sales_transfer_id = picking
        return self.action_view_sales_transfer()

    def action_view_sales_transfer(self):
        self.ensure_one()
        if not self.sales_transfer_id:
            raise UserError(_('No sales warehouse transfer has been created.'))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Sales Warehouse Transfer'),
            'res_model': 'stock.picking',
            'view_mode': 'form',
            'res_id': self.sales_transfer_id.id,
            'target': 'current',
        }

    def action_finish_sorting(self):
        for sorting in self:
            if sorting.state != 'output':
                raise UserError(_('Only sorting orders with output can be completed.'))
            if not sorting.output_picking_ids or any(
                picking.state != 'done' for picking in sorting.output_picking_ids
            ):
                raise UserError(_('Validate all sorted product receipts first.'))
            for line in sorting.line_ids:
                completed_qty = sum(
                    move.product_uom._compute_quantity(
                        move.quantity, line.product_uom_id,
                    )
                    for move in sorting.output_picking_ids.move_ids.filtered(
                        lambda stock_move: (
                            stock_move.state == 'done'
                            and stock_move.aqua_sorting_line_id == line
                        ),
                    )
                )
                if float_compare(
                    completed_qty, line.quantity,
                    precision_rounding=line.product_uom_id.rounding,
                ):
                    raise ValidationError(_(
                        'Sorted quantity for %(product)s must equal %(planned)s.',
                        product=line.product_id.display_name,
                        planned=line.quantity,
                    ))
            sorting.state = 'done'
        return True

    def action_create_landed_cost(self):
        self.ensure_one()
        if self.state != 'done' or not self.output_picking_ids:
            raise UserError(
                _('Complete the sorting order before applying landed costs.')
            )
        landed_cost = self.env['stock.landed.cost'].create({
            'picking_ids': [Command.set(self.output_picking_ids.ids)],
            'aqua_sorting_order_id': self.id,
        })
        return {
            'type': 'ir.actions.act_window',
            'name': _('Landed Cost'),
            'res_model': 'stock.landed.cost',
            'view_mode': 'form',
            'res_id': landed_cost.id,
            'target': 'current',
        }

    def _get_picking_action(self, pickings):
        if len(pickings) == 1:
            return {
                'type': 'ir.actions.act_window',
                'name': _('Stock Transfer'),
                'res_model': 'stock.picking',
                'view_mode': 'form',
                'res_id': pickings.id,
                'target': 'current',
            }
        return {
            'type': 'ir.actions.act_window',
            'name': _('Stock Transfers'),
            'res_model': 'stock.picking',
            'view_mode': 'tree,form',
            'domain': [('id', 'in', pickings.ids)],
            'target': 'current',
        }


class AquaLogisticsSortingLine(models.Model):
    _name = 'aqua.logistics.sorting.line'
    _description = 'Aqua Logistics Sorted Product'

    sorting_id = fields.Many2one(
        'aqua.logistics.sorting', required=True, ondelete='cascade', index=True,
    )
    company_id = fields.Many2one(
        related='sorting_id.company_id', store=True, readonly=True,
    )
    product_id = fields.Many2one(
        'product.product', string='Sorted Product', required=True,
        domain="[('detailed_type', '=', 'product')]",
    )
    quantity = fields.Float(string='Quantity', required=True)
    product_uom_id = fields.Many2one(
        related='product_id.uom_id', string='Unit of Measure', readonly=True,
    )
    cost_share = fields.Float(
        string='Source Cost Share (%)', required=True, default=0.0,
    )

    _sql_constraints = [
        (
            'sorting_product_unique',
            'unique(sorting_id, product_id)',
            'A sorted product can only be listed once per sorting order.',
        ),
        (
            'sorting_quantity_positive',
            'CHECK(quantity > 0)',
            'Sorted product quantities must be greater than zero.',
        ),
        (
            'cost_share_range',
            'CHECK(cost_share >= 0 AND cost_share <= 100)',
            'A product cost share must be between 0 and 100 percent.',
        ),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            sorting = self.env['aqua.logistics.sorting'].browse(
                vals.get('sorting_id'),
            )
            if sorting and sorting.state != 'draft':
                raise UserError(_('Sorted products cannot change after sorting starts.'))
        return super().create(vals_list)

    def write(self, vals):
        if any(line.sorting_id.state != 'draft' for line in self):
            raise UserError(_('Sorted products cannot change after sorting starts.'))
        return super().write(vals)

    def unlink(self):
        if any(line.sorting_id.state != 'draft' for line in self):
            raise UserError(_('Sorted products cannot change after sorting starts.'))
        return super().unlink()


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    aqua_sorting_order_id = fields.Many2one(
        'aqua.logistics.sorting', string='Sorting Order', copy=True, index=True,
    )
    aqua_sorting_phase = fields.Selection([
        ('input', 'Source Consumption'),
        ('output', 'Sorted Product Receipt'),
        ('transfer', 'Sales Warehouse Transfer'),
    ], copy=True, index=True)

    def action_view_aqua_sorting_order(self):
        self.ensure_one()
        if not self.aqua_sorting_order_id:
            raise UserError(_('This transfer is not linked to a sorting order.'))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Sorting Order'),
            'res_model': 'aqua.logistics.sorting',
            'view_mode': 'form',
            'res_id': self.aqua_sorting_order_id.id,
            'target': 'current',
        }


class StockMove(models.Model):
    _inherit = 'stock.move'

    aqua_sorting_order_id = fields.Many2one(
        'aqua.logistics.sorting', string='Sorting Order', copy=True, index=True,
    )
    aqua_sorting_line_id = fields.Many2one(
        'aqua.logistics.sorting.line', string='Sorted Product Line',
        copy=True, index=True,
    )


class StockLandedCost(models.Model):
    _inherit = 'stock.landed.cost'

    aqua_sorting_order_id = fields.Many2one(
        'aqua.logistics.sorting', string='Sorting Order',
        copy=False, index=True, ondelete='restrict',
    )
