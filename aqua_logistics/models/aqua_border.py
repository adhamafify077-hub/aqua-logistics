from odoo import fields, models


class AquaBorder(models.Model):
    _name = 'aqua.border'
    _description = 'Land Border'
    _order = 'sequence, name'

    name = fields.Char('Border', required=True, translate=True)
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    country_id = fields.Many2one('res.country', 'Country')

    _name_unique = models.Constraint('UNIQUE(name)', 'This border already exists.')