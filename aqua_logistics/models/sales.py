from collections import defaultdict

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
from odoo.tools.float_utils import float_compare


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    def action_confirm(self):
        for order in self:
            quantities_by_unit_product = defaultdict(float)
            for line in order.order_line.filtered(
                lambda sale_line: not sale_line.display_type
                and sale_line.product_id.detailed_type == 'product'
            ):
                if not line.aqua_logistics_unit_id:
                    raise ValidationError(_(
                        'Every storable product line must select a logistics '
                        'transport unit/container.'
                    ))
                if line.aqua_logistics_unit_id.shipment_id.state == 'closed':
                    raise ValidationError(_(
                        'Transport unit %(unit)s belongs to a closed shipment.',
                        unit=line.aqua_logistics_unit_id.name,
                    ))
                key = (line.aqua_logistics_unit_id, line.product_id)
                quantities_by_unit_product[key] += line.product_uom._compute_quantity(
                    line.product_uom_qty, line.product_id.uom_id,
                )
            for (unit, product), quantity in quantities_by_unit_product.items():
                available_quantity = unit._get_available_quantity(
                    product, exclude_orders=order,
                )
                if float_compare(
                    quantity,
                    available_quantity,
                    precision_rounding=product.uom_id.rounding,
                ) > 0:
                    raise ValidationError(_(
                        'Product %(product)s exceeds the available quantity '
                        'in transport unit %(unit)s.',
                        product=product.display_name,
                        unit=unit.name,
                    ))
        return super().action_confirm()


class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    aqua_logistics_unit_id = fields.Many2one(
        'aqua.logistics.unit',
        string='Logistics Container / Unit',
        ondelete='restrict',
        index=True,
        check_company=True,
        domain="[('company_id', '=', company_id), ('state', 'in', ('arrived', 'received')), ('shipment_id.state', '!=', 'closed')]",
    )

    @api.onchange('product_id')
    def _onchange_aqua_logistics_unit_domain(self):
        if not self.product_id:
            return {'domain': {'aqua_logistics_unit_id': []}}
        units = self.env['aqua.logistics.unit'].search([
            ('company_id', '=', self.company_id.id),
            ('state', 'in', ('arrived', 'received')),
            ('shipment_id.state', '!=', 'closed'),
        ])
        eligible_units = units.filtered(
            lambda unit: unit._get_available_quantity(
                self.product_id, exclude_orders=self.order_id,
            ) > 0,
        )
        return {
            'domain': {'aqua_logistics_unit_id': [('id', 'in', eligible_units.ids)]},
        }

    @api.constrains('aqua_logistics_unit_id', 'product_id', 'product_uom_qty')
    def _check_aqua_logistics_unit(self):
        for line in self:
            if (
                line.display_type or line.product_id.detailed_type != 'product'
                or line.order_id.state not in ('sale', 'done')
            ):
                continue
            if not line.aqua_logistics_unit_id:
                continue
            available_quantity = line.aqua_logistics_unit_id._get_available_quantity(
                line.product_id,
                exclude_orders=line.order_id,
            )
            quantity = line.product_uom._compute_quantity(
                line.product_uom_qty,
                line.product_id.uom_id,
            )
            if float_compare(
                quantity,
                available_quantity,
                precision_rounding=line.product_id.uom_id.rounding,
            ) > 0:
                raise ValidationError(_(
                    'Product %(product)s exceeds the available quantity '
                    'in transport unit %(unit)s.',
                    product=line.product_id.display_name,
                    unit=line.aqua_logistics_unit_id.name,
                ))


class AquaLogisticsUnit(models.Model):
    _inherit = 'aqua.logistics.unit'

    def _get_available_quantity(self, product, exclude_orders=None):
        self.ensure_one()
        received_quantity = 0.0
        consumed_quantity = 0.0
        sorted_quantity = 0.0
        scrapped_quantity = sum(
            scrap.product_uom_id._compute_quantity(
                scrap.scrap_qty, product.uom_id,
            )
            for scrap in self.scrap_ids.filtered(
                lambda scrap: (
                    scrap.state == 'done' and scrap.product_id == product
                ),
            )
        )

        for move in self.receipt_picking_ids.move_ids.filtered(
            lambda stock_move: (
                stock_move.state == 'done'
                and stock_move.product_id == product
            ),
        ):
            received_quantity += move.product_uom._compute_quantity(
                move.quantity, product.uom_id,
            )

        for move in self.sorting_order_ids.mapped(
            'input_picking_ids.move_ids',
        ).filtered(
            lambda stock_move: (
                stock_move.state == 'done'
                and stock_move.product_id == product
            ),
        ):
            consumed_quantity += move.product_uom._compute_quantity(
                move.quantity, product.uom_id,
            )

        for move in self.sorting_order_ids.mapped(
            'output_picking_ids.move_ids',
        ).filtered(
            lambda stock_move: (
                stock_move.state == 'done'
                and stock_move.product_id == product
            ),
        ):
            sorted_quantity += move.product_uom._compute_quantity(
                move.quantity, product.uom_id,
            )

        sale_lines = self.sale_line_ids.filtered(
            lambda line: (
                line.product_id == product
                and line.order_id.state in ('sale', 'done')
                and (not exclude_orders or line.order_id not in exclude_orders)
            ),
        )
        allocated_quantity = sum(
            line.product_uom._compute_quantity(
                line.product_uom_qty, product.uom_id,
            )
            for line in sale_lines
        )
        available_quantity = (
            received_quantity - consumed_quantity + sorted_quantity
            - allocated_quantity - scrapped_quantity
        )
        return max(available_quantity, 0.0)
