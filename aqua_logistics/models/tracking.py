from odoo import api, fields, models


class AquaLogisticsStageHistory(models.Model):
    _name = 'aqua.logistics.stage.history'
    _description = 'Aqua Logistics Tracking Stage History'
    _order = 'started_at desc, id desc'
    _rec_name = 'unit_id'

    unit_id = fields.Many2one(
        'aqua.logistics.unit', required=True, index=True, ondelete='cascade',
    )
    shipment_id = fields.Many2one(
        related='unit_id.shipment_id', store=True, readonly=True, index=True,
    )
    company_id = fields.Many2one(
        related='unit_id.company_id', store=True, readonly=True, index=True,
    )
    shipping_type = fields.Selection(
        related='unit_id.shipping_type', store=True, readonly=True, index=True,
    )
    carrier = fields.Char(related='shipment_id.carrier', store=True, readonly=True)
    stage = fields.Selection([
        ('new', 'New'),
        ('sailing', 'In Transit'),
        ('port_arrived', 'Arrived at Port'),
        ('customs_cleared', 'Customs Cleared'),
        ('inland_transit', 'Inland Transit'),
        ('at_border', 'At Border'),
        ('border_cleared', 'Border Cleared'),
        ('expected', 'Expected'),
        ('agriculture_documents', 'Documents Submitted'),
        ('arrived', 'Arrived'),
        ('received', 'Received'),
    ], required=True, index=True)
    started_at = fields.Datetime(required=True, index=True)
    ended_at = fields.Datetime()
    duration_days = fields.Float(
        compute='_compute_duration_days', store=True, group_operator='avg',
    )

    @api.depends('started_at', 'ended_at')
    def _compute_duration_days(self):
        for history in self:
            if history.started_at and history.ended_at:
                history.duration_days = (
                    history.ended_at - history.started_at
                ).total_seconds() / 86400
            else:
                history.duration_days = 0.0
