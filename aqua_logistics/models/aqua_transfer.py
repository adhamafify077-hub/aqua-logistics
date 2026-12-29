from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.fields import Command
from odoo.tools import formatLang


class AquaTransfer(models.Model):
    _name = 'aqua.transfer'
    _description = 'Container Internal Transfer'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'date desc, id desc'

    name = fields.Char(default='/', readonly=True, copy=False)
    state = fields.Selection([
        ('draft', 'Draft'), ('sent', 'Sent'), ('approved', 'Approved'), ('cancel', 'Cancelled'),
    ], 'Status', default='draft', required=True, readonly=True, copy=False, tracking=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company)
    date = fields.Date('Transfer Date', default=fields.Date.context_today, required=True)
    location_id = fields.Many2one(
        'stock.location', 'Source Location', required=True, domain="[('usage', '=', 'internal')]")
    location_dest_id = fields.Many2one(
        'stock.location', 'Destination Location', required=True, domain="[('usage', '=', 'internal')]")
    container_ids = fields.Many2many('aqua.container', string='Containers')
    line_ids = fields.One2many('aqua.transfer.line', 'transfer_id', 'Transfer Lines')
    picking_id = fields.Many2one('stock.picking', 'Transfer', readonly=True, copy=False)
    container_count = fields.Integer(compute='_compute_container_count')

    @api.depends('line_ids.container_id')
    def _compute_container_count(self):
        for transfer in self:
            transfer.container_count = len(transfer.line_ids.container_id)

    @api.onchange('container_ids', 'location_id')
    def _onchange_container_ids(self):
        """Propose everything available from the chosen containers at the source location."""
        if self.state != 'draft' or not self.location_id:
            return
        containers = self.container_ids._origin
        commands = [Command.clear()]
        for container in containers:
            for product in container.sudo().lot_ids.product_id:
                available = container._get_available_by_container(product, location=self.location_id).get(container)
                if available:
                    commands.append(Command.create({
                        'container_id': container.id, 'product_id': product.id,
                        'quantity': available, 'uom_id': product.uom_id.id}))
        self.line_ids = commands

    @api.model_create_multi
    def create(self, vals_list):
        last_numbers = {}
        for vals in vals_list:
            if vals.get('name', '/') == '/':
                date = fields.Date.to_date(vals.get('date')) or fields.Date.context_today(self)
                prefix = f"IT/{date.strftime('%Y/%m/%d')}/"
                if prefix not in last_numbers:
                    last = self.sudo().search([('name', '=like', f'{prefix}%')], order='name desc', limit=1)
                    last_numbers[prefix] = int(last.name.rsplit('/', 1)[1]) if last else 0
                last_numbers[prefix] += 1
                vals['name'] = f'{prefix}{last_numbers[prefix]:04d}'
        return super().create(vals_list)

    @api.ondelete(at_uninstall=False)
    def _unlink_except_approved(self):
        if any(transfer.state == 'approved' for transfer in self):
            raise UserError(_("An approved transfer cannot be deleted."))

    def _check_lines(self):
        self.ensure_one()
        if not self.line_ids:
            raise UserError(_("Add the products to transfer first."))
        if self.location_id == self.location_dest_id:
            raise UserError(_("The source and destination locations must differ."))
        needs = {}
        for line in self.line_ids:
            if line.quantity <= 0:
                raise UserError(_("Enter a quantity for %s.", line.product_id.display_name))
            key = (line.container_id, line.product_id)
            needs[key] = needs.get(key, 0.0) + line.uom_id._compute_quantity(line.quantity, line.product_id.uom_id)
        for (container, product), needed in needs.items():
            available = container._get_available_by_container(product, location=self.location_id).get(container, 0.0)
            if product.uom_id.compare(available, needed) < 0:
                raise UserError(_(
                    "Only %(available)s of %(product)s is available in %(container)s at %(location)s.",
                    available=formatLang(self.env, available, dp='Product Unit'), product=product.display_name,
                    container=container.consignment_no, location=self.location_id.display_name))

    def action_send(self):
        for transfer in self.filtered(lambda t: t.state == 'draft'):
            transfer._check_lines()
            transfer.state = 'sent'
        return True

    def action_approve(self):
        for transfer in self.filtered(lambda t: t.state == 'sent'):
            transfer._check_lines()
            warehouse = transfer.location_id.warehouse_id
            picking = self.env['stock.picking'].sudo().create({
                'picking_type_id': warehouse.int_type_id.id,
                'location_id': transfer.location_id.id,
                'location_dest_id': transfer.location_dest_id.id,
                'origin': transfer.name,
                'company_id': transfer.company_id.id,
                'move_ids': [Command.create({
                    'product_id': line.product_id.id,
                    'product_uom_qty': line.quantity,
                    'uom_id': line.uom_id.id,
                    'location_id': transfer.location_id.id,
                    'location_dest_id': transfer.location_dest_id.id,
                    'aqua_container_id': line.container_id.id,
                }) for line in transfer.line_ids],
            })
            picking.action_confirm()
            picking.action_assign()
            picking.move_ids.picked = True
            picking._action_done()
            transfer.write({'picking_id': picking.id, 'state': 'approved'})
        return True

    def action_cancel(self):
        if any(transfer.state == 'approved' for transfer in self):
            raise UserError(_("An approved transfer cannot be cancelled. Transfer the goods back instead."))
        self.state = 'cancel'
        return True

    def action_print(self):
        return self.env.ref('aqua_logistics.action_report_transfer').report_action(self)

    def action_view_picking(self):
        return self.picking_id._get_records_action()

    def action_view_containers(self):
        return self.line_ids.container_id._get_records_action(name=_("Shipment Tracking"))


class AquaTransferLine(models.Model):
    _name = 'aqua.transfer.line'
    _description = 'Container Internal Transfer Line'

    transfer_id = fields.Many2one('aqua.transfer', required=True, index=True, ondelete='cascade')
    company_id = fields.Many2one(related='transfer_id.company_id', store=True)
    container_id = fields.Many2one('aqua.container', 'Container', required=True, ondelete='restrict')
    product_id = fields.Many2one('product.product', 'Product', required=True)
    quantity = fields.Float(digits='Product Unit', required=True)
    uom_id = fields.Many2one(
        'uom.uom', 'Unit of Measure', compute='_compute_uom_id', store=True, readonly=False, required=True,
        precompute=True)

    @api.depends('product_id')
    def _compute_uom_id(self):
        for line in self:
            line.uom_id = line.product_id.uom_id