from collections import defaultdict

from odoo import _, api, Command, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools.float_utils import float_compare, float_is_zero


TRACKING_STAGES = {
    'sea': [
        ('new', 'New'),
        ('sailing', 'In Transit'),
        ('port_arrived', 'Arrived at Port'),
        ('customs_cleared', 'Customs Cleared'),
        ('inland_transit', 'Inland Transit'),
        ('arrived', 'Arrived'),
    ],
    'land': [
        ('new', 'New'),
        ('at_border', 'At Border'),
        ('border_cleared', 'Border Cleared'),
        ('arrived', 'Arrived'),
    ],
    'air': [
        ('new', 'New'),
        ('expected', 'Expected'),
        ('agriculture_documents', 'Documents Submitted'),
        ('received', 'Received'),
    ],
}


class AquaLogisticsShipment(models.Model):
    _name = 'aqua.logistics.shipment'
    _description = 'Aqua Logistics Shipment'
    _order = 'id desc'

    name = fields.Char(
        string='Shipment Reference', required=True, copy=False, readonly=True,
        default=lambda self: _('New'),
    )
    purchase_order_id = fields.Many2one(
        'purchase.order', string='Purchase Order', required=True,
        ondelete='restrict', index=True,
    )
    partner_id = fields.Many2one(
        related='purchase_order_id.partner_id', string='Vendor', store=True,
    )
    company_id = fields.Many2one(
        related='purchase_order_id.company_id', store=True, readonly=True,
    )
    currency_id = fields.Many2one(
        related='purchase_order_id.currency_id', readonly=True,
    )
    shipping_type = fields.Selection(
        related='purchase_order_id.aqua_shipping_type', string='Shipping Method',
        store=True, readonly=True,
    )
    expected_arrival = fields.Date(
        related='purchase_order_id.aqua_expected_arrival',
        string='Expected Arrival', readonly=False,
    )
    carrier = fields.Char(string='Carrier / Airline')
    carrier_reference = fields.Char(string='Carrier Reference')
    customs_broker_id = fields.Many2one('res.partner', string='Customs Broker')
    unit_count = fields.Integer(string='Number of Transport Units', default=1)
    state = fields.Selection([
        ('draft', 'Draft'),
        ('confirmed', 'In Progress'),
        ('arrived', 'Arrived'),
        ('closed', 'Closed'),
        ('cancelled', 'Cancelled'),
    ], default='draft', required=True, copy=False)
    closed_at = fields.Datetime(readonly=True, copy=False)
    unit_ids = fields.One2many(
        'aqua.logistics.unit', 'shipment_id', string='Transport Units',
        copy=True,
    )
    unit_total = fields.Integer(compute='_compute_unit_total', string='Units')
    arrived_unit_total = fields.Integer(
        compute='_compute_unit_totals', string='Arrived Units',
    )
    vendor_bill_payment_state = fields.Selection([
        ('not_invoiced', 'Not Invoiced'),
        ('unpaid', 'Unpaid'),
        ('partial', 'Partially Paid'),
        ('paid', 'Paid'),
    ], compute='_compute_vendor_bill_payment_state', string='Vendor Bill Status')

    _sql_constraints = [
        (
            'purchase_order_unique',
            'unique(purchase_order_id)',
            'A purchase order can only have one shipment.',
        ),
        (
            'unit_count_positive',
            'CHECK(unit_count > 0)',
            'The number of transport units must be greater than zero.',
        ),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', _('New')) == _('New'):
                vals['name'] = self.env['ir.sequence'].next_by_code(
                    'aqua.logistics.shipment',
                ) or _('New')
        return super().create(vals_list)

    @api.depends('unit_ids')
    def _compute_unit_total(self):
        for shipment in self:
            shipment.unit_total = len(shipment.unit_ids)

    @api.depends('unit_ids.state')
    def _compute_unit_totals(self):
        for shipment in self:
            shipment.arrived_unit_total = len(shipment.unit_ids.filtered(
                lambda unit: unit.state in ('arrived', 'received'),
            ))

    @api.depends(
        'unit_ids.receipt_picking_id.state',
        'unit_ids.receipt_picking_ids.state',
        'unit_ids.vendor_bill_id',
        'unit_ids.vendor_bill_id.state',
        'unit_ids.vendor_bill_id.payment_state',
    )
    def _compute_vendor_bill_payment_state(self):
        for shipment in self:
            bills = shipment.unit_ids.mapped('vendor_bill_id').filtered(
                lambda bill: bill.state != 'cancel',
            )
            if not bills:
                shipment.vendor_bill_payment_state = 'not_invoiced'
            elif len(bills) < len(shipment.unit_ids):
                shipment.vendor_bill_payment_state = 'partial'
            elif all(bill.payment_state == 'paid' for bill in bills):
                shipment.vendor_bill_payment_state = 'paid'
            elif any(
                bill.payment_state in ('paid', 'in_payment', 'partial')
                for bill in bills
            ):
                shipment.vendor_bill_payment_state = 'partial'
            else:
                shipment.vendor_bill_payment_state = 'unpaid'

    def action_generate_units(self):
        for shipment in self:
            if shipment.state != 'draft':
                raise UserError(_('Transport units can only be generated in Draft.'))
            if shipment.unit_ids:
                raise UserError(_('Transport units have already been generated.'))
            if shipment.unit_count < 1:
                raise ValidationError(_('Enter at least one transport unit.'))
            self.env['aqua.logistics.unit'].create([
                {'shipment_id': shipment.id}
                for _index in range(shipment.unit_count)
            ])
        return True

    def action_confirm(self):
        for shipment in self:
            if shipment.state != 'draft':
                raise UserError(_('Only draft shipments can be confirmed.'))
            if shipment.purchase_order_id.state not in ('purchase', 'done'):
                raise ValidationError(
                    _('The linked purchase order must still be confirmed.')
                )
            if shipment.purchase_order_id.picking_type_id.code != 'incoming':
                raise ValidationError(_(
                    'Logistics shipments are only available for incoming purchase orders.'
                ))
            if not shipment.unit_ids:
                raise ValidationError(_('Generate at least one transport unit first.'))
            if len(shipment.unit_ids) != shipment.unit_count:
                raise ValidationError(_(
                    'The generated transport unit count must match the requested count.'
                ))
            for unit in shipment.unit_ids:
                self.env['aqua.logistics.stage.history'].create({
                    'unit_id': unit.id,
                    'stage': unit.state,
                    'started_at': fields.Datetime.now(),
                })

            ordered_quantities = {
                line.id: line.product_qty
                for line in shipment.purchase_order_id.order_line
                if (
                    not line.display_type
                    and line.product_id
                    and line.product_id.detailed_type != 'service'
                )
            }
            if not ordered_quantities:
                raise ValidationError(
                    _('The purchase order must contain at least one product.')
                )
            allocated_quantities = defaultdict(float)
            for unit_line in shipment.unit_ids.mapped('line_ids'):
                if unit_line.order_line_id.id not in ordered_quantities:
                    raise ValidationError(
                        _('A transport unit contains a product not on the purchase order.')
                    )
                allocated_quantities[unit_line.order_line_id.id] += unit_line.quantity

            for order_line_id, ordered_qty in ordered_quantities.items():
                order_line = self.env['purchase.order.line'].browse(order_line_id)
                allocated_qty = allocated_quantities[order_line_id]
                if float_compare(
                    allocated_qty, ordered_qty, precision_rounding=order_line.product_uom.rounding,
                ):
                    raise ValidationError(_(
                        'The allocated quantity for %(product)s is %(allocated)s; '
                        'the purchase order quantity is %(ordered)s.',
                        product=order_line.product_id.display_name,
                        allocated=allocated_qty,
                        ordered=ordered_qty,
                    ))

            purchase_pickings = shipment.purchase_order_id.picking_ids.filtered(
                lambda picking: picking.state != 'cancel',
            )
            if any(
                picking.state == 'done'
                or any(move.state == 'done' for move in picking.move_ids)
                for picking in purchase_pickings
            ):
                raise UserError(_(
                    'A standard purchase receipt is already completed. Create the '
                    'logistics shipment before validating any purchase receipt.'
                ))
            purchase_pickings.action_cancel()
            shipment.state = 'confirmed'
        return True

    def action_cancel(self):
        for shipment in self:
            if shipment.state != 'draft':
                raise UserError(_(
                    'Only draft shipments can be cancelled. A shipment in progress '
                    'has replaced the standard purchase receipt flow.'
                ))
            shipment.state = 'cancelled'
        return True

    def action_reset_to_draft(self):
        for shipment in self:
            if shipment.state != 'cancelled':
                raise UserError(_('Only cancelled shipments can be reset to Draft.'))
            shipment.unit_ids.write({
                'state': TRACKING_STAGES[shipment.shipping_type][0][0],
                'actual_arrival': False,
            })
            shipment.unit_ids.mapped('stage_history_ids').filtered(
                lambda history: not history.ended_at,
            ).write({'ended_at': fields.Datetime.now()})
            shipment.state = 'draft'
        return True

    def action_close_shipment(self):
        for shipment in self:
            if shipment.state not in ('arrived',):
                raise UserError(_('Only arrived shipments can be closed.'))
            if any(
                unit.state not in ('arrived', 'received')
                or not unit.receipt_picking_ids
                or any(picking.state != 'done' for picking in unit.receipt_picking_ids)
                for unit in shipment.unit_ids
            ):
                raise ValidationError(_(
                    'Every transport unit must have arrived and all warehouse '
                    'receipts must be validated before closing the shipment.'
                ))
            if any(
                not unit.vendor_bill_id or unit.vendor_bill_id.state == 'cancel'
                for unit in shipment.unit_ids
            ):
                raise ValidationError(_(
                    'Create a valid vendor bill for every transport unit before '
                    'closing the shipment.'
                ))
            if any(
                sorting.state != 'done'
                for sorting in shipment.unit_ids.mapped('sorting_order_ids')
            ):
                raise ValidationError(_(
                    'Complete or remove every sorting order before closing the shipment.'
                ))
            shipment.write({
                'state': 'closed',
                'closed_at': fields.Datetime.now(),
            })
        return True

    def action_open_settlement_report(self):
        self.ensure_one()
        if self.state != 'closed':
            raise UserError(_('Close the shipment before generating its settlement report.'))
        report = self.env['aqua.logistics.settlement.report'].create({
            'shipment_id': self.id,
        })
        report.action_refresh()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Shipment Settlement'),
            'res_model': 'aqua.logistics.settlement.report',
            'view_mode': 'form',
            'res_id': report.id,
            'target': 'current',
        }

class AquaLogisticsUnit(models.Model):
    _name = 'aqua.logistics.unit'
    _description = 'Aqua Logistics Tracking Unit'
    _order = 'id'

    name = fields.Char(string='Unit Reference', required=True, copy=False, readonly=True,
                       default=lambda self: _('New'))
    shipment_id = fields.Many2one(
        'aqua.logistics.shipment', required=True, ondelete='cascade', index=True,
    )
    purchase_order_id = fields.Many2one(
        related='shipment_id.purchase_order_id', store=True, readonly=True,
    )
    partner_id = fields.Many2one(
        related='purchase_order_id.partner_id', store=True, readonly=True,
    )
    shipping_type = fields.Selection(
        related='shipment_id.shipping_type', store=True, readonly=True,
    )
    company_id = fields.Many2one(related='shipment_id.company_id', store=True)
    tracking_number = fields.Char(string='Container / Truck / Airway Bill No.')
    state = fields.Selection(
        selection=lambda self: self._get_tracking_stages(),
        default='new', required=True, copy=False, index=True, readonly=True,
    )
    expected_arrival = fields.Date(string='Expected Arrival')
    actual_arrival = fields.Date(string='Actual Arrival', readonly=True)
    arrival_delay_days = fields.Integer(
        string='Arrival Delay (Days)', compute='_compute_arrival_delay_days',
    )
    customs_reference = fields.Char(string='Customs Clearance No.')
    duplicate_customs_reference = fields.Boolean(
        compute='_compute_duplicate_customs_reference',
    )
    customs_document_ids = fields.Many2many(
        'ir.attachment',
        relation='aqua_logistics_unit_customs_document_rel',
        column1='unit_id',
        column2='attachment_id',
        string='Customs Documents',
    )
    customs_invoice = fields.Char(string='Customs Invoice No.')
    port_yard = fields.Char(string='Port / Yard')
    inland_transport = fields.Selection([
        ('truck', 'Truck'),
        ('rail', 'Rail'),
        ('other', 'Other'),
    ], string='Inland Transport')
    driver_name = fields.Char(string='Driver')
    driver_phone = fields.Char(string='Driver Phone')
    departure_date = fields.Date(string='Departure Date')
    line_ids = fields.One2many(
        'aqua.logistics.unit.line', 'unit_id', string='Allocated Products',
        copy=True,
    )
    receipt_picking_id = fields.Many2one(
        'stock.picking', string='Warehouse Receipt', copy=False, readonly=True,
        ondelete='restrict',
    )
    receipt_picking_ids = fields.One2many(
        'stock.picking', 'aqua_logistics_unit_id', string='All Receipts',
        readonly=True,
    )
    vendor_bill_id = fields.Many2one(
        'account.move', string='Vendor Bill', copy=False, readonly=True,
        ondelete='restrict',
    )
    vendor_bill_payment_state = fields.Selection(
        related='vendor_bill_id.payment_state', string='Bill Payment Status',
        readonly=True,
    )
    sorting_order_ids = fields.One2many(
        'aqua.logistics.sorting', 'unit_id', string='Sorting Orders',
    )
    sale_line_ids = fields.One2many(
        'sale.order.line', 'aqua_logistics_unit_id', string='Sales Lines',
    )
    scrap_ids = fields.One2many(
        'stock.scrap', 'aqua_logistics_unit_id', string='Damage / Scrap Orders',
    )
    stage_history_ids = fields.One2many(
        'aqua.logistics.stage.history', 'unit_id', string='Stage History',
    )
    port_charges = fields.Monetary(
        string='Port / Yard Charges', currency_field='currency_id',
    )
    currency_id = fields.Many2one(
        related='shipment_id.currency_id', readonly=True,
    )
    carrier = fields.Char(related='shipment_id.carrier', readonly=True)
    customs_broker_id = fields.Many2one(
        related='shipment_id.customs_broker_id', readonly=True,
    )

    @api.depends('expected_arrival', 'actual_arrival', 'state')
    def _compute_arrival_delay_days(self):
        for unit in self:
            end_date = unit.actual_arrival
            if not end_date and unit.state not in ('arrived', 'received'):
                end_date = fields.Date.context_today(unit)
            unit.arrival_delay_days = max(
                (end_date - unit.expected_arrival).days, 0,
            ) if end_date and unit.expected_arrival else 0

    @api.depends('customs_reference')
    def _compute_duplicate_customs_reference(self):
        for unit in self:
            unit.duplicate_customs_reference = bool(
                unit.customs_reference and self.search_count([
                    ('id', '!=', unit.id),
                    ('customs_reference', '=', unit.customs_reference),
                    ('company_id', '=', unit.company_id.id),
                ])
            )

    @api.onchange('customs_reference')
    def _onchange_customs_reference_duplicate_warning(self):
        if self.customs_reference and self.duplicate_customs_reference:
            return {
                'warning': {
                    'title': _('Duplicate Customs Reference'),
                    'message': _(
                        'Another transport unit already uses this customs '
                        'reference. This is only a warning; review the existing '
                        'record using the button before continuing.'
                    ),
                },
            }

    def action_view_duplicate_customs_reference(self):
        self.ensure_one()
        duplicate = self.search([
            ('id', '!=', self.id),
            ('customs_reference', '=', self.customs_reference),
            ('company_id', '=', self.company_id.id),
        ], limit=1)
        if not duplicate:
            raise UserError(_('No prior transport unit has this customs reference.'))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Transport Unit With Duplicate Customs Reference'),
            'res_model': 'aqua.logistics.unit',
            'view_mode': 'form',
            'res_id': duplicate.id,
            'target': 'current',
        }

    @api.model
    def _get_tracking_stages(self):
        return list(dict.fromkeys(
            stage for stages in TRACKING_STAGES.values() for stage in stages
        ))

    @api.model
    def name_create(self, name):
        raise UserError(_(
            'Transport units must be generated from a shipment.'
        ))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', _('New')) == _('New'):
                vals['name'] = self.env['ir.sequence'].next_by_code(
                    'aqua.logistics.unit',
                ) or _('New')
            shipment = self.env['aqua.logistics.shipment'].browse(
                vals.get('shipment_id'),
            )
            if shipment and shipment.shipping_type:
                vals.setdefault('state', TRACKING_STAGES[shipment.shipping_type][0][0])
                vals.setdefault('expected_arrival', shipment.expected_arrival)
            if shipment and shipment.state != 'draft':
                raise UserError(
                    _('Transport units can only be added to a draft shipment.')
                )
        return super().create(vals_list)

    def action_advance_tracking(self):
        for unit in self:
            if unit.shipment_id.state != 'confirmed':
                raise UserError(
                    _('Tracking can only advance while the shipment is in progress.')
                )
            if not unit.tracking_number:
                raise ValidationError(
                    _('Enter the container, truck, or airway bill number first.')
                )
            stages = TRACKING_STAGES[unit.shipping_type]
            stage_codes = [stage[0] for stage in stages]
            current_index = stage_codes.index(unit.state)
            if current_index == len(stages) - 1:
                raise UserError(_('This transport unit has already arrived.'))
            next_state = stage_codes[current_index + 1]
            if next_state in ('arrived', 'received'):
                unit.actual_arrival = fields.Date.context_today(unit)
            now = fields.Datetime.now()
            active_history = unit.stage_history_ids.filtered(
                lambda history: not history.ended_at,
            )[:1]
            if active_history:
                active_history.write({'ended_at': now})
            self.env['aqua.logistics.stage.history'].create({
                'unit_id': unit.id,
                'stage': next_state,
                'started_at': now,
            })
            unit.state = next_state

            shipment = unit.shipment_id
            if shipment.unit_ids and all(
                transport_unit.state == TRACKING_STAGES[shipment.shipping_type][-1][0]
                for transport_unit in shipment.unit_ids
            ):
                shipment.state = 'arrived'
        return True

    def action_create_receipt(self):
        self.ensure_one()
        if self.shipment_id.state not in ('confirmed', 'arrived'):
            raise UserError(_('The shipment must be in progress to create a receipt.'))
        if self.state != TRACKING_STAGES[self.shipping_type][-1][0]:
            raise UserError(_('The transport unit must arrive before receiving it.'))
        if self.receipt_picking_ids:
            return self.action_view_receipt()
        if not self.line_ids:
            raise ValidationError(
                _('Allocate product quantities to this transport unit first.')
            )

        order = self.purchase_order_id
        picking_type = order.picking_type_id
        picking = self.env['stock.picking'].create({
            'picking_type_id': picking_type.id,
            'location_id': order.partner_id.property_stock_supplier.id,
            'location_dest_id': order._get_destination_location(),
            'partner_id': order.dest_address_id.id,
            'company_id': order.company_id.id,
            'origin': '%s - %s' % (order.name, self.name),
            'aqua_logistics_unit_id': self.id,
        })
        move_values = []
        for allocation in self.line_ids:
            purchase_line = allocation.order_line_id
            quantity, uom = purchase_line.product_uom._adjust_uom_quantities(
                allocation.quantity, purchase_line.product_id.uom_id,
            )
            move_values.append(purchase_line._prepare_stock_move_vals(
                picking,
                purchase_line._get_stock_move_price_unit(),
                quantity,
                uom,
            ) | {'aqua_logistics_unit_line_id': allocation.id})

        moves = self.env['stock.move'].create(move_values)
        moves._action_confirm()
        self.receipt_picking_id = picking
        return self.action_view_receipt()

    def action_view_receipt(self):
        self.ensure_one()
        if not self.receipt_picking_ids:
            raise UserError(_('No warehouse receipt has been created for this unit.'))
        if len(self.receipt_picking_ids) == 1:
            return {
                'type': 'ir.actions.act_window',
                'name': _('Warehouse Receipt'),
                'res_model': 'stock.picking',
                'view_mode': 'form',
                'res_id': self.receipt_picking_ids.id,
                'target': 'current',
            }
        return {
            'type': 'ir.actions.act_window',
            'name': _('Warehouse Receipt'),
            'res_model': 'stock.picking',
            'view_mode': 'tree,form',
            'domain': [('id', 'in', self.receipt_picking_ids.ids)],
            'target': 'current',
        }

    def action_create_vendor_bill(self):
        self.ensure_one()
        if (
            not self.receipt_picking_ids
            or any(picking.state not in ('done', 'cancel') for picking in self.receipt_picking_ids)
        ):
            raise UserError(_('Validate the warehouse receipt before creating a bill.'))
        if self.vendor_bill_id:
            return self.action_view_vendor_bill()

        quantities_by_line = defaultdict(float)
        for move in self.receipt_picking_ids.move_ids.filtered(
            lambda stock_move: stock_move.state == 'done',
        ):
            allocation = move.aqua_logistics_unit_line_id
            if allocation:
                quantities_by_line[allocation.order_line_id.id] += (
                    move.product_uom._compute_quantity(
                        move.quantity, allocation.order_line_id.product_uom,
                    )
                )

        order = self.purchase_order_id
        invoice_vals = order._prepare_invoice()
        invoice_vals.update({
            'ref': self.tracking_number or self.name,
            'invoice_origin': '%s - %s' % (order.name, self.name),
            'aqua_logistics_unit_id': self.id,
        })
        invoice = self.env['account.move'].create(invoice_vals)
        invoice_lines = []
        for purchase_line_id, received_quantity in quantities_by_line.items():
            purchase_line = self.env['purchase.order.line'].browse(purchase_line_id)
            quantity_to_bill = min(
                received_quantity,
                max(purchase_line.product_qty - purchase_line.qty_invoiced, 0.0),
            )
            if float_compare(
                quantity_to_bill, 0.0,
                precision_rounding=purchase_line.product_uom.rounding,
            ) <= 0:
                continue
            line_vals = purchase_line._prepare_account_move_line(move=invoice)
            line_vals['quantity'] = quantity_to_bill
            untaxed_amount = purchase_line.taxes_id.with_context(
                round=False, round_base=False,
            ).compute_all(
                purchase_line.price_unit_discounted,
                currency=purchase_line.order_id.currency_id,
                quantity=quantity_to_bill,
                product=purchase_line.product_id,
            )['total_excluded']
            line_vals['balance'] = purchase_line.currency_id._convert(
                untaxed_amount,
                invoice.company_id.currency_id,
                invoice.company_id,
                invoice.invoice_date or fields.Date.context_today(invoice),
                round=False,
            )
            invoice_lines.append(Command.create(line_vals))
        if not invoice_lines:
            raise UserError(
                _('There are no received quantities left to bill for this unit.')
            )
        invoice.write({'invoice_line_ids': invoice_lines})
        self.vendor_bill_id = invoice
        return self.action_view_vendor_bill()

    def action_view_vendor_bill(self):
        self.ensure_one()
        if not self.vendor_bill_id:
            raise UserError(_('No vendor bill has been created for this unit.'))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Vendor Bill'),
            'res_model': 'account.move',
            'view_mode': 'form',
            'res_id': self.vendor_bill_id.id,
            'target': 'current',
        }

    def action_create_sorting(self):
        self.ensure_one()
        if not self.receipt_picking_ids or any(
            picking.state != 'done' for picking in self.receipt_picking_ids
        ):
            raise UserError(_('Validate all transport-unit receipts before sorting.'))
        if not self.vendor_bill_id:
            raise UserError(_('Create the transport unit vendor bill before sorting.'))
        unsorted_lines = self.line_ids - self.sorting_order_ids.mapped('source_line_id')
        sorting = self.sorting_order_ids[:1]
        if unsorted_lines:
            source_line = unsorted_lines[:1]
            received_quantity = 0.0
            for move in self.receipt_picking_ids.move_ids.filtered(
                lambda stock_move: (
                    stock_move.state == 'done'
                    and stock_move.aqua_logistics_unit_line_id == source_line
                ),
            ):
                received_quantity += move.product_uom._compute_quantity(
                    move.quantity, source_line.product_uom_id,
                )
            if float_is_zero(
                received_quantity,
                precision_rounding=source_line.product_uom_id.rounding,
            ):
                raise UserError(
                    _('There is no received quantity available for this product to sort.')
                )
            sorting = self.env['aqua.logistics.sorting'].create({
                'unit_id': self.id,
                'source_line_id': source_line.id,
                'source_quantity': received_quantity,
            })
        elif not sorting:
            raise UserError(_('This transport unit has no allocated products to sort.'))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Sorting Order'),
            'res_model': 'aqua.logistics.sorting',
            'view_mode': 'form',
            'res_id': sorting.id,
            'target': 'current',
        }

    def action_open_sales(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Sales Lines'),
            'res_model': 'sale.order.line',
            'view_mode': 'tree,form',
            'domain': [('aqua_logistics_unit_id', '=', self.id)],
            'context': {'create': False},
            'target': 'current',
        }

    def action_open_scraps(self):
        self.ensure_one()
        action = self.env['ir.actions.actions']._for_xml_id('stock.action_stock_scrap')
        product_ids = (
            self.line_ids.mapped('product_id')
            | self.sorting_order_ids.mapped('line_ids.product_id')
        ).ids
        location = (
            self.sorting_order_ids.filtered(
                lambda sorting: sorting.output_picking_ids,
            )[:1].output_picking_id.location_dest_id
            or self.receipt_picking_ids[:1].location_dest_id
        )
        action.update({
            'domain': [('aqua_logistics_unit_id', '=', self.id)],
            'context': {
                **self.env.context,
                'default_aqua_logistics_unit_id': self.id,
                'default_origin': self.name,
                'default_location_id': location.id,
                'product_ids': product_ids,
            },
        })
        return action

    @api.constrains('state', 'shipping_type')
    def _check_tracking_stage_matches_shipping_type(self):
        for unit in self:
            valid_stages = {
                stage[0] for stage in TRACKING_STAGES[unit.shipping_type]
            }
            if unit.state not in valid_stages:
                raise ValidationError(
                    _('The tracking stage does not match the shipping method.')
                )


class AquaLogisticsUnitLine(models.Model):
    _name = 'aqua.logistics.unit.line'
    _description = 'Aqua Logistics Unit Product Allocation'

    unit_id = fields.Many2one(
        'aqua.logistics.unit', required=True, ondelete='cascade', index=True,
    )
    order_line_id = fields.Many2one(
        'purchase.order.line', string='Purchase Order Line', required=True,
        ondelete='restrict',
    )
    product_id = fields.Many2one(
        related='order_line_id.product_id', string='Product', store=True,
        readonly=True,
    )
    quantity = fields.Float(string='Quantity', required=True, default=0.0)
    product_uom_id = fields.Many2one(
        related='order_line_id.product_uom', string='Unit of Measure',
        readonly=True,
    )
    shipment_id = fields.Many2one(
        related='unit_id.shipment_id', store=True, readonly=True,
    )
    company_id = fields.Many2one(
        related='unit_id.company_id', store=True, readonly=True,
    )

    _sql_constraints = [
        (
            'unit_order_line_unique',
            'unique(unit_id, order_line_id)',
            'A purchase order line can only appear once per transport unit.',
        ),
        (
            'quantity_positive',
            'CHECK(quantity > 0)',
            'Allocated quantity must be greater than zero.',
        ),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            unit = self.env['aqua.logistics.unit'].browse(vals.get('unit_id'))
            if unit and unit.shipment_id.state != 'draft':
                raise UserError(
                    _('Product allocations cannot be changed after tracking starts.')
                )
        return super().create(vals_list)

    def write(self, vals):
        if any(line.unit_id.shipment_id.state != 'draft' for line in self):
            raise UserError(
                _('Product allocations cannot be changed after tracking starts.')
            )
        return super().write(vals)

    def unlink(self):
        if any(line.unit_id.shipment_id.state != 'draft' for line in self):
            raise UserError(
                _('Product allocations cannot be changed after tracking starts.')
            )
        return super().unlink()

    @api.constrains('order_line_id', 'unit_id')
    def _check_order_line_shipment(self):
        for line in self:
            if line.order_line_id.order_id != line.unit_id.purchase_order_id:
                raise ValidationError(
                    _('The allocated purchase order line must belong to this shipment.')
                )


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    aqua_logistics_unit_id = fields.Many2one(
        'aqua.logistics.unit', string='Transport Unit', copy=True, index=True,
    )

    def action_view_aqua_logistics_unit(self):
        self.ensure_one()
        if not self.aqua_logistics_unit_id:
            raise UserError(_('This receipt is not linked to a logistics unit.'))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Transport Unit'),
            'res_model': 'aqua.logistics.unit',
            'view_mode': 'form',
            'res_id': self.aqua_logistics_unit_id.id,
            'target': 'current',
        }


class StockMove(models.Model):
    _inherit = 'stock.move'

    aqua_logistics_unit_line_id = fields.Many2one(
        'aqua.logistics.unit.line', string='Transport Unit Allocation',
        copy=True, index=True,
    )


class AccountMove(models.Model):
    _inherit = 'account.move'

    aqua_logistics_unit_id = fields.Many2one(
        'aqua.logistics.unit', string='Logistics Transport Unit',
        copy=False, index=True, ondelete='restrict',
    )


class StockScrap(models.Model):
    _inherit = 'stock.scrap'

    aqua_logistics_unit_id = fields.Many2one(
        'aqua.logistics.unit', string='Logistics Transport Unit',
        copy=False, index=True, ondelete='restrict',
    )

    def action_validate(self):
        self.ensure_one()
        for scrap in self.filtered('aqua_logistics_unit_id'):
            unit = scrap.aqua_logistics_unit_id
            if scrap.company_id != unit.company_id:
                raise ValidationError(_(
                    'The scrap company must match the logistics transport unit.'
                ))
            pending_scraps = unit.scrap_ids.filtered(
                lambda item: (
                    item.product_id == scrap.product_id
                    and item.state == 'draft'
                ),
            )
            pending_quantity = sum(
                item.product_uom_id._compute_quantity(
                    item.scrap_qty, scrap.product_id.uom_id,
                )
                for item in pending_scraps
            )
            available_quantity = unit._get_available_quantity(scrap.product_id)
            if float_compare(
                pending_quantity, available_quantity,
                precision_rounding=scrap.product_id.uom_id.rounding,
            ) > 0:
                raise ValidationError(_(
                    'The damage quantity for %(product)s exceeds the remaining '
                    'quantity in transport unit %(unit)s.',
                    product=scrap.product_id.display_name,
                    unit=unit.name,
                ))
        return super().action_validate()
