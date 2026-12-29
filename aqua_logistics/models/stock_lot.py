from odoo import fields, models


class StockLot(models.Model):
    _inherit = 'stock.lot'

    aqua_container_id = fields.Many2one(
        'aqua.container', 'Container', index='btree_not_null', ondelete='restrict', readonly=True)