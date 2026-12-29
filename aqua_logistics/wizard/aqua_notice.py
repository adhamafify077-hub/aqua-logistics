from odoo import _, api, fields, models


class AquaNotice(models.TransientModel):
    _name = 'aqua.notice'
    _description = 'Shipment Notice'

    kind = fields.Selection([
        ('missing', 'Missing Data'),
        ('mismatch', 'Quantity Mismatch'),
        ('duplicate', 'Duplicate Customs Number'),
        ('sale_missing', 'Line Without Container'),
        ('sale_short', 'Quantity Not Available'),
        ('sale_none', 'Quantity Not Available Anywhere'),
    ], required=True)
    message = fields.Char()
    shipment_id = fields.Many2one('aqua.shipment')
    container_id = fields.Many2one('aqua.container')
    sale_order_id = fields.Many2one('sale.order')
    sale_line_id = fields.Many2one('sale.order.line')
    line_ids = fields.One2many('aqua.notice.line', 'notice_id')
    # Missing data of the shipment order, typed here and saved on it
    missing_fields = fields.Char()
    bl_number = fields.Char(related='shipment_id.bl_number', readonly=False)
    shipping_line_id = fields.Many2one(related='shipment_id.shipping_line_id', readonly=False)
    airline_id = fields.Many2one(related='shipment_id.airline_id', readonly=False)
    border_id = fields.Many2one(related='shipment_id.border_id', readonly=False)
    eta = fields.Date(related='shipment_id.eta', readonly=False)
    has_missing_quantity = fields.Boolean(compute='_compute_has_missing_quantity')

    @api.depends('line_ids.shipment_line_id')
    def _compute_has_missing_quantity(self):
        for notice in self:
            notice.has_missing_quantity = bool(notice.line_ids.shipment_line_id)

    @api.model
    def _open(self, kind, title, rows, **vals):
        messages = {
            'missing': _("Complete the following data before confirming:"),
            'mismatch': _("The total of the units does not equal the purchase order quantity."),
            'sale_missing': _("Choose the container on every line before confirming."),
            'sale_short': _(
                "Each line sells from one container. A new line can be added with the remaining quantity from "
                "another container."),
            'sale_none': _("The containers in this warehouse do not hold the required quantity. Reduce it to confirm."),
        }
        notice = self.create({
            'message': messages.get(kind),
            **vals,
            'kind': kind,
            'line_ids': [fields.Command.create(row) for row in rows],
        })
        return {
            'type': 'ir.actions.act_window',
            'name': title,
            'res_model': self._name,
            'res_id': notice.id,
            'view_mode': 'form',
            'views': [(False, 'form')],
            'target': 'new',
        }

    @api.model
    def _open_duplicate(self, number, containers, **vals):
        return self._open(
            'duplicate', _("Notice: this customs declaration number is already registered"),
            [{'container_id': container.id} for container in containers],
            message=_("Declaration %s is registered on another shipment. Review it before continuing.", number),
            **vals)

    def action_open_previous(self):
        return self.line_ids.container_id[:1]._get_records_action()

    def action_continue(self):
        self.ensure_one()
        if self.container_id:
            self.container_id.with_context(aqua_ignore_duplicate=True).action_next_stage()
        elif self.shipment_id:
            self.shipment_id.with_context(aqua_ignore_duplicate=True).action_confirm()
        return {'type': 'ir.actions.act_window_close'}

    def action_complete(self):
        """Save what was typed on the shipment and confirm it; whatever is still wrong opens its own notice."""
        self.ensure_one()
        for line in self.line_ids:
            if line.unit_id and line.value:
                line.unit_id.unit_no = line.value.strip()
            if line.shipment_line_id and line.quantity > 0:
                line.shipment_line_id.quantity = line.quantity
        result = self.shipment_id.action_confirm()
        return result if isinstance(result, dict) else {'type': 'ir.actions.act_window_close'}

    def action_split(self):
        self.ensure_one()
        self.sale_order_id._aqua_split_line(self.sale_line_id)
        return {'type': 'ir.actions.act_window_close'}


class AquaNoticeLine(models.TransientModel):
    _name = 'aqua.notice.line'
    _description = 'Shipment Notice Line'

    notice_id = fields.Many2one('aqua.notice', required=True, ondelete='cascade')
    line_no = fields.Integer('Line')
    label = fields.Char()
    place = fields.Char('Place')
    quantity = fields.Float(digits='Product Unit')
    available = fields.Float(digits='Product Unit')
    result = fields.Char()
    is_total = fields.Boolean()
    unit_id = fields.Many2one('aqua.container', 'Unit')
    shipment_line_id = fields.Many2one('aqua.shipment.line')
    value = fields.Char('Value')
    container_id = fields.Many2one('aqua.container', 'Code')
    shipment_id = fields.Many2one(related='container_id.shipment_id', string='Shipment Order')
    partner_id = fields.Many2one(related='container_id.partner_id', string='Supplier')
    arrival_date = fields.Date(related='container_id.arrival_date')