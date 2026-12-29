from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import float_compare, float_is_zero, format_date, formatLang

from .purchase_order import TRANSPORT_TYPES

PAYMENT_STATES = [('not_paid', 'Not Paid'), ('partial', 'Partially Paid'), ('paid', 'Paid')]


class AquaShipment(models.Model):
    _name = 'aqua.shipment'
    _description = 'Shipment Order'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'id desc'

    name = fields.Char('Shipment Number', default='/', copy=False, readonly=True, index='trigram')
    purchase_id = fields.Many2one(
        'purchase.order', 'Purchase Order', required=True, readonly=True, index=True, ondelete='restrict')
    company_id = fields.Many2one(related='purchase_id.company_id', store=True, index=True)
    partner_id = fields.Many2one(related='purchase_id.partner_id', string='Supplier', store=True, index=True)
    picking_type_id = fields.Many2one(related='purchase_id.picking_type_id', string='Deliver To')
    transport_type = fields.Selection(TRANSPORT_TYPES, required=True, readonly=True)
    state = fields.Selection([
        ('draft', 'Draft'),
        ('incoming', 'Incoming'),
        ('received', 'Goods Received'),
        ('sold', 'Sold'),
        ('closed', 'Closed'),
    ], 'Status', compute='_compute_state', store=True, tracking=True, index=True)
    is_confirmed = fields.Boolean(copy=False, readonly=True)
    is_closed = fields.Boolean(copy=False, readonly=True)

    invoice_ref = fields.Char('Invoice Number', tracking=True)
    invoice_date = fields.Date('Invoice Date')
    bl_number = fields.Char('Bill of Lading (BL)', tracking=True)
    shipping_line_id = fields.Many2one('res.partner', 'Shipping Line', tracking=True)
    airline_id = fields.Many2one('res.partner', 'Airline', tracking=True)
    border_id = fields.Many2one('aqua.border', 'Border', tracking=True)
    broker_id = fields.Many2one('res.partner', 'Customs Broker', tracking=True)
    eta = fields.Date('Expected Arrival (ETA)', tracking=True)
    customs_no = fields.Char('Customs Declaration No.', tracking=True)
    customs_date = fields.Date('Customs Declaration Date')

    unit_count = fields.Integer('Number of Units', default=1)
    container_ids = fields.One2many('aqua.container', 'shipment_id', 'Containers', readonly=True)
    container_count = fields.Integer(compute='_compute_counts', store=True)
    line_ids = fields.One2many('aqua.shipment.line', 'shipment_id', 'Units and Products')
    match_html = fields.Html('Purchase Order Match', compute='_compute_match_html', sanitize=False)
    origin_note = fields.Char(compute='_compute_origin_note')
    missing_note = fields.Char(compute='_compute_missing_note')
    note = fields.Html('Notes')

    arrived_count = fields.Integer('Arrived Units', compute='_compute_counts', store=True)
    paid_count = fields.Integer('Paid Units', compute='_compute_counts', store=True)
    payment_state = fields.Selection(
        PAYMENT_STATES, 'Payment', compute='_compute_counts', store=True, index=True)
    arrival_state = fields.Selection([
        ('none', 'Not Arrived'), ('partial', 'Partially Arrived'), ('done', 'Arrived'),
    ], 'Arrival', compute='_compute_counts', store=True)
    payment_label = fields.Char('Supplier Payment Status', compute='_compute_labels')
    arrival_label = fields.Char('Arrival Status', compute='_compute_labels')

    has_receipt = fields.Boolean(compute='_compute_counts', store=True)
    picking_count = fields.Integer(compute='_compute_document_counts')
    bill_count = fields.Integer(compute='_compute_document_counts')
    sorting_count = fields.Integer(compute='_compute_document_counts')
    sale_count = fields.Integer(compute='_compute_document_counts')
    next_step = fields.Selection([('bill', 'Create Bill'), ('sorting', 'Sorting')], compute='_compute_next_step')

    _purchase_unique = models.Constraint(
        'UNIQUE(purchase_id)', 'This purchase order already has a shipment order.')

    # ------------------------------------------------------------ computes

    @api.depends('is_confirmed', 'is_closed', 'container_ids.stock_state')
    def _compute_state(self):
        for shipment in self:
            states = set(shipment.container_ids.mapped('stock_state'))
            if shipment.is_closed:
                shipment.state = 'closed'
            elif not shipment.is_confirmed:
                shipment.state = 'draft'
            elif states == {'sold'}:
                shipment.state = 'sold'
            elif states and states <= {'received', 'sold'}:
                shipment.state = 'received'
            else:
                shipment.state = 'incoming'

    @api.depends('container_ids.is_arrived', 'container_ids.is_received', 'container_ids.payment_state')
    def _compute_counts(self):
        for shipment in self:
            containers = shipment.container_ids
            total = len(containers)
            arrived = len(containers.filtered('is_arrived'))
            paid = len(containers.filtered(lambda c: c.payment_state == 'paid'))
            started = containers.filtered(lambda c: c.payment_state != 'not_paid')
            shipment.container_count = total
            shipment.has_receipt = any(containers.mapped('is_received'))
            shipment.arrived_count = arrived
            shipment.paid_count = paid
            shipment.payment_state = 'paid' if total and paid == total else 'partial' if started else 'not_paid'
            shipment.arrival_state = 'done' if total and arrived == total else 'partial' if arrived else 'none'

    @api.depends('container_count', 'arrived_count', 'paid_count', 'payment_state')
    @api.depends_context('lang')
    def _compute_labels(self):
        for shipment in self:
            total = shipment.container_count
            if shipment.paid_count:
                shipment.payment_label = _("Paid %(count)s of %(total)s", count=shipment.paid_count, total=total)
            elif shipment.payment_state == 'partial':
                shipment.payment_label = _("Partially Paid")
            else:
                shipment.payment_label = _("Not Paid")
            if shipment.arrived_count:
                shipment.arrival_label = _(
                    "Arrived %(count)s of %(total)s", count=shipment.arrived_count, total=total)
            else:
                shipment.arrival_label = _("Not Arrived")

    @api.depends('line_ids.quantity', 'line_ids.product_id', 'line_ids.uom_id', 'purchase_id.order_line.product_qty')
    @api.depends_context('lang')
    def _compute_match_html(self):
        for shipment in self:
            rows = Markup()
            for row in shipment._get_match_rows():
                ok = row['matched']
                rows += Markup(
                    '<tr><td>%s</td><td class="text-end">%s</td><td class="text-end">%s</td>'
                    '<td class="text-end">%s <span class="badge rounded-pill ms-2 %s">%s</span></td></tr>'
                ) % (
                    row['product'].display_name,
                    formatLang(self.env, row['ordered'], dp='Product Unit'),
                    formatLang(self.env, row['total'], dp='Product Unit'),
                    formatLang(self.env, abs(row['difference']), dp='Product Unit'),
                    'text-bg-success' if ok else 'text-bg-danger',
                    _("Matched") if ok else _("Not Matched"),
                )
            shipment.match_html = rows and Markup(
                '<div class="fw-bold mb-1">%s</div><table class="table table-sm mb-0"><thead><tr>'
                '<th>%s</th><th class="text-end">%s</th><th class="text-end">%s</th><th class="text-end">%s</th>'
                '</tr></thead><tbody>%s</tbody></table>'
            ) % (
                _("Purchase Order Match"), _("Product"), _("Ordered Quantity"), _("Total"), _("Difference"), rows)

    @api.depends('purchase_id')
    @api.depends_context('lang')
    def _compute_origin_note(self):
        for shipment in self:
            shipment.origin_note = _(
                "The shipment order was created from purchase order %(order)s on %(date)s.",
                order=shipment.purchase_id.name,
                date=format_date(self.env, shipment.create_date or fields.Date.today()))

    @api.depends(
        'state', 'transport_type', 'bl_number', 'shipping_line_id', 'eta', 'border_id', 'airline_id',
        'line_ids.unit_no', 'line_ids.quantity', 'container_ids')
    @api.depends_context('lang')
    def _compute_missing_note(self):
        for shipment in self:
            labels = []
            if shipment.state == 'draft' and shipment.container_ids:
                names, units, goods = shipment._get_missing_data()
                descriptions = shipment.fields_get(names, ['string'])
                labels = [descriptions[name]['string'] for name in names]
                if units:
                    labels.append(shipment._get_unit_labels()[0])
                if goods:
                    labels.append(_("Quantity"))
            shipment.missing_note = _("Required before confirming: %s", _(", ").join(labels)) if labels else False

    @api.depends('line_ids.next_step')
    def _compute_next_step(self):
        for shipment in self:
            steps = shipment.line_ids.mapped('next_step')
            shipment.next_step = 'sorting' if 'sorting' in steps else 'bill' if 'bill' in steps else False

    def _compute_document_counts(self):
        for shipment in self:
            containers = shipment.container_ids
            shipment.picking_count = len(containers.receipt_ids.filtered(lambda p: p.state != 'cancel'))
            shipment.bill_count = len(containers.sudo().bill_ids.filtered(lambda m: m.state != 'cancel'))
            shipment.sorting_count = len(containers.sorting_ids.filtered(lambda s: s.aqua_sorting_state != 'cancel'))
            shipment.sale_count = len(containers.sudo().sale_line_ids.order_id)

    # ------------------------------------------------------------ CRUD

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            order = self.env['purchase.order'].browse(vals['purchase_id'])
            if vals.get('name', '/') == '/':
                vals['name'] = self.env['ir.sequence'].with_company(order.company_id).next_by_code('aqua.shipment')
            vals['transport_type'] = order.aqua_transport_type
            # Land trucks have no ETA of their own: the date comes from the purchase order.
            if order.aqua_transport_type == 'land' and not vals.get('eta') and order.date_planned:
                vals['eta'] = fields.Date.context_today(self, order.date_planned)
        return super().create(vals_list)

    def write(self, vals):
        names = [name for name in ('shipping_line_id', 'airline_id', 'broker_id') if name in vals]
        before = {shipment: {name: shipment[name] for name in names} for shipment in self}
        result = super().write(vals)
        for shipment in self if names else []:
            kept = self.env['aqua.container']
            for name in names:
                old, new = before[shipment][name], shipment[name]
                if old == new:
                    continue
                # A container changed by hand, or already billed by its party, keeps its own.
                follow = shipment.container_ids.filtered(lambda c: c[name] == old and not c._is_party_billed(name))
                follow.write({name: new.id})
                kept |= shipment.container_ids.filtered(lambda c: c[name] != new)
            if kept:
                shipment.message_post(body=_(
                    "These containers kept their own company or broker: %s", ', '.join(kept.mapped('name'))))
        return result

    @api.ondelete(at_uninstall=False)
    def _unlink_only_draft(self):
        if any(shipment.state != 'draft' for shipment in self):
            raise UserError(_("Only draft shipment orders can be deleted."))

    def unlink(self):
        self.container_ids.unlink()
        return super().unlink()

    # ------------------------------------------------------------ units

    def _get_order_lines(self):
        self.ensure_one()
        return self.purchase_id.order_line.filtered(
            lambda l: not l.display_type and l.product_id.type == 'consu' and l.product_qty > 0)

    def action_generate_units(self):
        """Create one container/truck/waybill per unit, with a line per ordered product."""
        for shipment in self:
            if shipment.state != 'draft':
                raise UserError(_("Units can only be generated on a draft shipment."))
            if shipment.unit_count < 1:
                raise UserError(_("Enter the number of units first."))
            order_lines = shipment._get_order_lines()
            if not order_lines:
                raise UserError(_("The purchase order has no products to ship."))
            extra = shipment.container_ids.sorted('number')[shipment.unit_count:]
            extra.unlink()
            existing = len(shipment.container_ids)
            for number in range(existing + 1, shipment.unit_count + 1):
                self.env['aqua.container'].create({
                    'shipment_id': shipment.id,
                    'number': number,
                    'name': f'{shipment.purchase_id.name}-{number:02d}',
                    'consignment_no': shipment.partner_id._aqua_next_consignment(),
                    'line_ids': [fields.Command.create({
                        'purchase_line_id': line.id,
                        'product_id': line.product_id.id,
                        'uom_id': line.uom_id.id,
                        'quantity': line.product_qty if shipment.unit_count == 1 else 0.0,
                    }) for line in order_lines],
                })
            shipment.invalidate_recordset(['container_ids', 'line_ids'])
        return True

    def _get_match_rows(self):
        """Compare the total of the units with the purchase order, product by product."""
        self.ensure_one()
        rows = {}
        for line in self._get_order_lines():
            row = rows.setdefault(line.product_id, {
                'product': line.product_id, 'uom': line.product_id.uom_id, 'ordered': 0.0, 'total': 0.0})
            row['ordered'] += line.uom_id._compute_quantity(line.product_qty, row['uom'])
        for line in self.line_ids:
            row = rows.get(line.product_id)
            if row:
                row['total'] += line.uom_id._compute_quantity(line.quantity, row['uom'])
        digits = self.env['decimal.precision'].precision_get('Product Unit')
        for row in rows.values():
            row['difference'] = row['total'] - row['ordered']
            row['matched'] = float_is_zero(row['difference'], precision_digits=digits)
        return list(rows.values())

    # ------------------------------------------------------------ confirm / close

    def _get_missing_data(self):
        """Return the empty fields of the shipment, the units without a number and those without a quantity."""
        self.ensure_one()
        required = {
            'sea': ['bl_number', 'shipping_line_id', 'eta'],
            'land': ['border_id'],
            'air': ['airline_id', 'eta'],
        }[self.transport_type]
        names = [name for name in required if not self[name]]
        units = goods = self.env['aqua.container']
        # Read from the lines, where the user types them.
        for container in self.container_ids._origin.sorted('number'):
            lines = self.line_ids.filtered(lambda l: l.container_id._origin == container)
            if not any(lines.mapped('unit_no') if lines else [container.unit_no]):
                units |= container
            if not any(lines.mapped('quantity')):
                goods |= container
        return names, units, goods

    def _get_unit_labels(self):
        return {
            'sea': (_("Container Number"), _("Container %s")),
            'land': (_("Truck Number"), _("Truck %s")),
            'air': (_("Air Waybill (AWB)"), _("Waybill %s")),
        }[self.transport_type]

    def action_confirm(self):
        self.ensure_one()
        if self.state != 'draft':
            raise UserError(_("This shipment is already confirmed."))
        if not self.container_ids:
            raise UserError(_("Generate the units of the shipment before confirming it."))
        Notice = self.env['aqua.notice']
        names, units, goods = self._get_missing_data()
        if names or units or goods:
            # What is missing is typed in the dialog itself.
            label, place = self._get_unit_labels()
            rows = [{
                'label': label, 'place': place % container.name, 'unit_id': container.id,
            } for container in units] + [{
                'label': _("Quantity"),
                'place': f'{place % line.container_id.name} - {line.product_id.display_name}',
                'shipment_line_id': line.id,
            } for line in goods.line_ids]
            return Notice._open(
                'missing', _("Complete the Shipment Data"), rows, shipment_id=self.id, missing_fields=','.join(names))
        rows = self._get_match_rows()
        if any(not row['matched'] for row in rows):
            return Notice._open('mismatch', _("The shipment cannot be confirmed"), [{
                'label': row['product'].display_name,
                'quantity': row['ordered'],
                'available': row['total'],
                'result': self._get_difference_label(row),
            } for row in rows if not row['matched']], shipment_id=self.id)
        if self.customs_no and not self.env.context.get('aqua_ignore_duplicate'):
            duplicates = self.env['aqua.container']._get_customs_duplicates(self.customs_no, self)
            if duplicates:
                return Notice._open_duplicate(self.customs_no, duplicates, shipment_id=self.id)
        self.line_ids.filtered(lambda l: not l.quantity).unlink()
        self.line_ids.product_id._aqua_prepare_for_shipment(self.company_id)
        self.is_confirmed = True
        self.container_ids._on_shipment_confirmed()
        return True

    def _get_difference_label(self, row):
        quantity = f"{formatLang(self.env, abs(row['difference']), dp='Product Unit')} {row['uom'].name}"
        if row['difference'] < 0:
            return _("Short %s", quantity)
        return _("Over %s", quantity)

    def action_close(self):
        for shipment in self:
            if shipment.state != 'sold':
                raise UserError(_("A shipment is closed after all its units are sold."))
            shipment.is_closed = True
        return True

    # ------------------------------------------------------------ smart buttons

    def action_view_purchase(self):
        self.ensure_one()
        return self.purchase_id._get_records_action()

    def action_view_containers(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _("Shipment Tracking"),
            'res_model': 'aqua.container',
            'view_mode': 'list,form' if self.container_count > 1 else 'form',
            'domain': [('shipment_id', '=', self.id)],
            'res_id': self.container_ids.id if self.container_count == 1 else False,
        }

    def action_view_receipts(self):
        return self.container_ids.receipt_ids.filtered(
            lambda p: p.state != 'cancel')._get_records_action(name=_("Receipts"))

    def action_view_bills(self):
        return self.container_ids.bill_ids.filtered(
            lambda m: m.state != 'cancel')._get_records_action(name=_("Vendor Bills"))

    def action_view_sortings(self):
        return self.container_ids.sorting_ids.filtered(
            lambda s: s.aqua_sorting_state != 'cancel')._get_records_action(name=_("Sorting Orders"))

    def action_create_bills(self):
        self.ensure_one()
        containers = self.line_ids.filtered(lambda l: l.next_step == 'bill').container_id
        for container in containers:
            container.action_create_bill()
        return containers.action_view_bills()

    def action_sort(self):
        """Sort from the shipment: open the only container waiting, or let the user choose one."""
        self.ensure_one()
        lines = self.line_ids.filtered(lambda l: l.next_step == 'sorting')
        if not lines:
            raise UserError(_("Nothing is left to sort in this shipment."))
        if len(lines) == 1:
            return lines.action_sort()
        return {
            'type': 'ir.actions.act_window',
            'name': _("Choose What to Sort"),
            'res_model': 'aqua.shipment.line',
            'view_mode': 'list',
            'views': [(self.env.ref('aqua_logistics.view_shipment_line_list_sort').id, 'list')],
            'domain': [('id', 'in', lines.ids)],
            'target': 'new',
        }

    def action_view_sales(self):
        return self.container_ids.sale_line_ids.order_id._get_records_action(name=_("Sales Orders"))

    def _open_statement(self, xmlid):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id(xmlid)
        action['domain'] = [('shipment_id', '=', self.id)]
        action['context'] = {}
        return action

    def action_open_trace(self):
        return self._open_statement('aqua_logistics.action_report_trace')

    def action_open_settlement(self):
        action = self._open_statement('aqua_logistics.action_report_settlement')
        action['name'] = action['display_name'] = _("Supplier Settlement: %s", self.partner_id.display_name)
        return action

    def action_open_sales_statement(self):
        action = self._open_statement('aqua_logistics.action_report_sales')
        action['domain'] = [('aqua_container_id.shipment_id', '=', self.id), ('state', '=', 'sale')]
        return action


class AquaShipmentLine(models.Model):
    _name = 'aqua.shipment.line'
    _description = 'Shipment Unit Product'
    _order = 'shipment_id, number, id'
    _rec_name = 'product_id'

    container_id = fields.Many2one(
        'aqua.container', 'Container / Truck / Waybill', required=True, index=True, ondelete='cascade')
    number = fields.Integer(related='container_id.number', store=True)
    shipment_id = fields.Many2one(related='container_id.shipment_id', store=True, index=True)
    company_id = fields.Many2one(related='container_id.company_id', store=True)
    next_step = fields.Selection([('bill', 'Create Bill'), ('sorting', 'Sorting')], compute='_compute_next_step')
    to_sort_qty = fields.Float('Quantity to Sort', compute='_compute_next_step', digits='Product Unit')
    is_first = fields.Boolean(compute='_compute_is_first')
    consignment_no = fields.Char(related='container_id.consignment_no')
    unit_no = fields.Char(related='container_id.unit_no', readonly=False, string='Unit Number')
    purchase_line_id = fields.Many2one('purchase.order.line', required=True, index=True, ondelete='restrict')
    product_id = fields.Many2one('product.product', 'Product', required=True, readonly=True)
    origin_country_id = fields.Many2one('res.country', 'Origin')
    quantity = fields.Float('Quantity', digits='Product Unit')
    uom_id = fields.Many2one('uom.uom', 'Unit', required=True, readonly=True)
    pallets = fields.Integer('Pallets')
    received_qty = fields.Float('Received', digits='Product Unit', readonly=True, copy=False)
    # Shown on the shipment after confirmation
    stage = fields.Selection(related='container_id.stage')
    receipt_id = fields.Many2one(related='container_id.receipt_id')
    bill_id = fields.Many2one(related='container_id.bill_id')
    bill_state = fields.Selection(related='container_id.bill_state')
    stock_state = fields.Selection(related='container_id.stock_state')
    shipment_state = fields.Selection(related='shipment_id.state', string='Shipment Status')

    _quantity_positive = models.Constraint('CHECK(quantity >= 0)', 'The quantity cannot be negative.')

    @api.depends('container_id.is_received', 'container_id.stock_state', 'container_id.bill_ids.state',
                 'container_id.sorting_ids.aqua_sorting_state', 'container_id.sorting_ids.product_qty', 'product_id')
    def _compute_next_step(self):
        """What to do next for the received goods of the line, straight from the shipment."""
        for line in self:
            container = line.container_id
            step, quantity = False, 0.0
            if container.is_received and container.stock_state != 'closed':
                quantity = container._get_unsorted_by_product()[line.product_id]
                started = container.sorting_ids.filtered(
                    lambda s: s.product_id == line.product_id and s.aqua_sorting_state in ('draft', 'ready'))
                if line.product_id.uom_id.compare(quantity, 0.0) > 0:
                    step = 'sorting' if started or container.bill_id else 'bill' if line.is_first else False
            line.next_step = step
            line.to_sort_qty = quantity

    def action_create_bill(self):
        self.ensure_one()
        return self.container_id.action_create_bill()

    def action_sort(self):
        self.ensure_one()
        return self.container_id._open_sorting(self.product_id)

    @api.depends('container_id.line_ids')
    def _compute_is_first(self):
        for line in self:
            line.is_first = line._origin == line.container_id._origin.line_ids.sorted('id')[:1]

    def write(self, vals):
        if 'quantity' in vals:
            digits = self.env['decimal.precision'].precision_get('Product Unit')
            for line in self:
                if line.shipment_id.is_confirmed and float_compare(
                        line.quantity, vals['quantity'], precision_digits=digits):
                    raise UserError(_("Quantities cannot change after the shipment is confirmed."))
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _unlink_only_draft(self):
        if any(line.shipment_id.is_confirmed and line.quantity for line in self):
            raise UserError(_("Products cannot be removed after the shipment is confirmed."))