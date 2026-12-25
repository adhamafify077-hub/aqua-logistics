from odoo import _, api, fields, models
from odoo.exceptions import UserError


class PurchaseOrder(models.Model):
    _inherit = 'purchase.order'

    aqua_shipping_type = fields.Selection([
        ('sea', 'Sea'),
        ('land', 'Land'),
        ('air', 'Air'),
    ], string='Shipping Method', required=True, default='sea', copy=True)
    aqua_expected_arrival = fields.Date(string='Expected Shipping Arrival')
    aqua_shipment_ids = fields.One2many(
        'aqua.logistics.shipment', 'purchase_order_id', string='Shipments',
    )
    aqua_shipment_count = fields.Integer(
        string='Shipment Count', compute='_compute_aqua_shipment_count',
    )

    def write(self, vals):
        if 'aqua_shipping_type' in vals:
            for order in self:
                if (
                    order.aqua_shipping_type != vals['aqua_shipping_type']
                    and (
                        order.state in ('purchase', 'done')
                        or order.aqua_shipment_ids
                    )
                ):
                    raise UserError(
                        _('The shipping method cannot be changed after confirmation '
                          'or shipment creation.')
                    )
        return super().write(vals)

    @api.depends('aqua_shipment_ids')
    def _compute_aqua_shipment_count(self):
        for order in self:
            order.aqua_shipment_count = len(order.aqua_shipment_ids)

    def action_create_aqua_shipment(self):
        self.ensure_one()
        if self.state not in ('purchase', 'done'):
            raise UserError(_('Confirm the purchase order before creating a shipment.'))

        shipment = self.env['aqua.logistics.shipment'].search(
            [('purchase_order_id', '=', self.id)], limit=1,
        )
        if not shipment:
            shipment = self.env['aqua.logistics.shipment'].create({
                'purchase_order_id': self.id,
            })
        return {
            'type': 'ir.actions.act_window',
            'name': _('Shipment'),
            'res_model': 'aqua.logistics.shipment',
            'view_mode': 'form',
            'res_id': shipment.id,
            'target': 'current',
        }

    def action_view_aqua_shipments(self):
        self.ensure_one()
        action = self.env['ir.actions.actions']._for_xml_id(
            'aqua_logistics.action_aqua_logistics_shipment',
        )
        action['domain'] = [('purchase_order_id', '=', self.id)]
        action['context'] = {'default_purchase_order_id': self.id}
        if self.aqua_shipment_count == 1:
            action['view_mode'] = 'form'
            action['res_id'] = self.aqua_shipment_ids.id
        return action
