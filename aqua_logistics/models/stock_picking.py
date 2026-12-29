from odoo import api, fields, models


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    aqua_container_id = fields.Many2one('aqua.container', 'Container', index='btree_not_null', readonly=True)
    aqua_shipment_id = fields.Many2one(related='aqua_container_id.shipment_id', string='Shipment')
    aqua_unit_no = fields.Char(related='aqua_container_id.unit_no', string='Container Number')
    aqua_consignment_no = fields.Char(related='aqua_container_id.consignment_no', string='Consignment Number')
    aqua_bl_number = fields.Char(related='aqua_container_id.bl_number', string='BL Number')
    aqua_broker_id = fields.Many2one(related='aqua_container_id.broker_id', string='Broker')
    aqua_transport_type = fields.Selection(related='aqua_container_id.transport_type')
    aqua_container_count = fields.Integer(compute='_compute_aqua_container_count')

    @api.depends('move_ids.aqua_container_id', 'aqua_container_id')
    def _compute_aqua_container_count(self):
        for picking in self:
            picking.aqua_container_count = len(picking.aqua_container_id | picking.move_ids.aqua_container_id)

    def action_aqua_view_shipment(self):
        return self.aqua_shipment_id._get_records_action()

    def action_aqua_view_containers(self):
        return (self.aqua_container_id | self.move_ids.aqua_container_id)._get_records_action()