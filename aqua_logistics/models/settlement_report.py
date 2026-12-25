from odoo import fields, models


class AquaLogisticsSettlementReport(models.TransientModel):
    _name = 'aqua.logistics.settlement.report'
    _description = 'Aqua Logistics Shipment Settlement Report'

    shipment_id = fields.Many2one(
        'aqua.logistics.shipment', required=True, readonly=True,
    )
    line_ids = fields.One2many(
        'aqua.logistics.settlement.report.line', 'report_id',
        string='Product Settlement',
    )

    @staticmethod
    def _quantity_from_moves(moves, product):
        return sum(
            move.product_uom._compute_quantity(move.quantity, product.uom_id)
            for move in moves.filtered(
                lambda item: item.state == 'done' and item.product_id == product,
            )
        )

    def action_refresh(self):
        self.ensure_one()
        self.line_ids.unlink()
        values = []
        for unit in self.shipment_id.unit_ids:
            receipt_moves = unit.receipt_picking_ids.move_ids
            sorted_moves = unit.sorting_order_ids.mapped(
                'output_picking_ids.move_ids',
            )
            products = (
                receipt_moves.filtered(lambda move: move.state == 'done').product_id
                | sorted_moves.filtered(lambda move: move.state == 'done').product_id
                | unit.sale_line_ids.filtered(
                    lambda line: line.order_id.state in ('sale', 'done'),
                ).product_id
                | unit.scrap_ids.filtered(
                    lambda scrap: scrap.state == 'done',
                ).product_id
            )
            total_received = sum(
                self._quantity_from_moves(receipt_moves, product)
                + self._quantity_from_moves(sorted_moves, product)
                for product in products
            )
            for product in products:
                received = self._quantity_from_moves(receipt_moves, product)
                sorted_quantity = self._quantity_from_moves(sorted_moves, product)
                damaged = sum(
                    scrap.product_uom_id._compute_quantity(
                        scrap.scrap_qty, product.uom_id,
                    )
                    for scrap in unit.scrap_ids.filtered(
                        lambda scrap: (
                            scrap.state == 'done' and scrap.product_id == product
                        ),
                    )
                )
                sold_lines = unit.sale_line_ids.filtered(
                    lambda line: (
                        line.product_id == product
                        and line.order_id.state in ('sale', 'done')
                    ),
                )
                sold = sum(
                    line.product_uom._compute_quantity(
                        line.product_uom_qty, product.uom_id,
                    )
                    for line in sold_lines
                )
                landed_cost = sum(
                    unit.sorting_order_ids.mapped(
                        'landed_cost_ids.valuation_adjustment_lines',
                    ).filtered(
                        lambda adjustment: adjustment.product_id == product,
                    ).mapped('additional_landed_cost')
                )
                values.append({
                    'report_id': self.id,
                    'unit_id': unit.id,
                    'product_id': product.id,
                    'quantity_received': received,
                    'quantity_sorted': sorted_quantity,
                    'quantity_damaged': damaged,
                    'quantity_sold': sold,
                    'quantity_remaining': unit._get_available_quantity(product),
                    'vendor_amount': sum(
                        invoice_line.price_subtotal
                        for invoice_line in unit.vendor_bill_id.invoice_line_ids
                        if invoice_line.product_id == product
                    ),
                    'sales_amount': sum(sold_lines.mapped('price_subtotal')),
                    'landed_cost_amount': landed_cost,
                    'port_charges': (
                        unit.port_charges
                        * (received + sorted_quantity) / total_received
                        if total_received else 0.0
                    ),
                })
        self.env['aqua.logistics.settlement.report.line'].create(values)
        return {'type': 'ir.actions.client', 'tag': 'reload'}


class AquaLogisticsSettlementReportLine(models.TransientModel):
    _name = 'aqua.logistics.settlement.report.line'
    _description = 'Aqua Logistics Shipment Settlement Product Line'
    _order = 'unit_id, product_id'

    report_id = fields.Many2one(
        'aqua.logistics.settlement.report', required=True, ondelete='cascade',
    )
    unit_id = fields.Many2one(
        'aqua.logistics.unit', string='Transport Unit', readonly=True,
    )
    product_id = fields.Many2one(
        'product.product', string='Product', readonly=True,
    )
    quantity_received = fields.Float(readonly=True)
    quantity_sorted = fields.Float(readonly=True)
    quantity_damaged = fields.Float(readonly=True)
    quantity_sold = fields.Float(readonly=True)
    quantity_remaining = fields.Float(readonly=True)
    vendor_amount = fields.Monetary(
        currency_field='currency_id', readonly=True,
    )
    sales_amount = fields.Monetary(
        currency_field='currency_id', readonly=True,
    )
    landed_cost_amount = fields.Monetary(
        currency_field='currency_id', readonly=True,
    )
    port_charges = fields.Monetary(currency_field='currency_id', readonly=True)
    expenses_amount = fields.Monetary(
        compute='_compute_expenses_amount', currency_field='currency_id',
    )
    net_amount = fields.Monetary(
        compute='_compute_net_amount', currency_field='currency_id',
    )
    currency_id = fields.Many2one(
        related='unit_id.currency_id', readonly=True,
    )

    def _compute_expenses_amount(self):
        for line in self:
            line.expenses_amount = line.landed_cost_amount + line.port_charges

    def _compute_net_amount(self):
        for line in self:
            line.net_amount = line.sales_amount - line.vendor_amount - line.expenses_amount
