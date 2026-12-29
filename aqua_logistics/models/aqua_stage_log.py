from odoo import api, fields, models

from .purchase_order import TRANSPORT_TYPES


class AquaStageLog(models.Model):
    _name = 'aqua.stage.log'
    _description = 'Tracking Stage Duration'
    _order = 'container_id, date_start, id'

    container_id = fields.Many2one('aqua.container', required=True, index=True, ondelete='cascade')
    company_id = fields.Many2one(related='container_id.company_id', store=True)
    transport_type = fields.Selection(TRANSPORT_TYPES, required=True)
    stage = fields.Selection(selection=lambda self: self.env['aqua.container']._get_stages(), required=True)
    date_start = fields.Datetime('Entered On', required=True)
    date_end = fields.Datetime('Left On')
    days = fields.Float('Days', compute='_compute_days', store=True, digits=(16, 1), aggregator='avg')

    @api.depends('date_start', 'date_end')
    def _compute_days(self):
        for log in self:
            log.days = (log.date_end - log.date_start).total_seconds() / 86400 if log.date_end else 0.0