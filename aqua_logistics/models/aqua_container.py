from collections import defaultdict

from odoo import _, api, fields, models
from odoo.exceptions import RedirectWarning, UserError
from odoo.fields import Command, Domain
from odoo.tools import float_compare, float_is_zero

from .aqua_container_charge import CHARGE_KINDS
from .aqua_shipment import PAYMENT_STATES
from .purchase_order import TRANSPORT_TYPES

STAGES = [
    ('new', 'New'),
    # Sea
    ('sailing', 'Sailing'),
    ('at_port', 'Arrived at Port'),
    ('cleared', 'Cleared'),
    ('in_transit', 'In Transit'),
    # Land
    ('at_border', 'At the Border'),
    ('left_border', 'Left the Border'),
    # Sea and land
    ('arrived', 'Arrived'),
    # Air
    ('expected', 'Expected'),
    ('docs_submitted', 'Documents Submitted to Agriculture'),
    ('delivered', 'Handed Over'),
]
STAGE_FLOW = {
    'sea': ['new', 'sailing', 'at_port', 'cleared', 'in_transit', 'arrived'],
    'land': ['new', 'at_border', 'left_border', 'arrived'],
    'air': ['new', 'expected', 'docs_submitted', 'delivered'],
}
FINAL_STAGES = ('arrived', 'delivered')
# The charge billed by each party of the container.
PARTY_CHARGES = {
    'broker_id': 'clearance',
    'shipping_line_id': 'freight',
    'airline_id': 'freight',
    'transport_partner_id': 'transport',
}


class AquaContainer(models.Model):
    _name = 'aqua.container'
    _description = 'Container, Truck or Air Waybill'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'id desc'
    _rec_names_search = ('name', 'consignment_no', 'unit_no')

    # ------------------------------------------------------------ identity
    name = fields.Char('Code', required=True, readonly=True, index='trigram')
    number = fields.Integer(required=True, readonly=True)
    consignment_no = fields.Char('Consignment No.', required=True, readonly=True, index='trigram', copy=False)
    unit_no = fields.Char('Container / Truck / AWB No.', tracking=True, index='trigram')
    shipment_id = fields.Many2one(
        'aqua.shipment', 'Shipment Order', required=True, readonly=True, index=True, ondelete='cascade')
    transport_type = fields.Selection(related='shipment_id.transport_type', store=True, index=True)
    is_tracked = fields.Boolean(related='shipment_id.is_confirmed', store=True, index=True)
    purchase_id = fields.Many2one(related='shipment_id.purchase_id', store=True, index=True)
    company_id = fields.Many2one(related='shipment_id.company_id', store=True, index=True)
    currency_id = fields.Many2one(related='company_id.currency_id')
    line_ids = fields.One2many('aqua.shipment.line', 'container_id', 'Products')

    # ------------------------------------------------------------ from the shipment order
    partner_id = fields.Many2one(related='shipment_id.partner_id', string='Supplier', store=True, index=True)
    bl_number = fields.Char(related='shipment_id.bl_number')
    invoice_ref = fields.Char(related='shipment_id.invoice_ref')
    invoice_date = fields.Date(related='shipment_id.invoice_date')
    # Filled from the shipment order, then each container can have its own.
    shipping_line_id = fields.Many2one(
        'res.partner', 'Shipping Line', compute='_compute_parties', store=True, readonly=False, tracking=True)
    airline_id = fields.Many2one(
        'res.partner', 'Airline', compute='_compute_parties', store=True, readonly=False, tracking=True)
    border_id = fields.Many2one(related='shipment_id.border_id', store=True)
    broker_id = fields.Many2one(
        'res.partner', 'Customs Broker', compute='_compute_parties', store=True, readonly=False, tracking=True)
    carrier_id = fields.Many2one(
        'res.partner', 'Shipping Line or Airline', compute='_compute_carrier_id', store=True)
    eta = fields.Date(
        'Expected Arrival (ETA)', compute='_compute_eta', store=True, readonly=False, tracking=True, index=True)

    # ------------------------------------------------------------ tracking
    stage = fields.Selection(
        STAGES, 'Stage', default='new', required=True, readonly=True, copy=False, index=True, tracking=True,
        group_expand='_group_expand_stage')
    stage_sea = fields.Selection([s for s in STAGES if s[0] in STAGE_FLOW['sea']], compute='_compute_stage_bars')
    stage_land = fields.Selection([s for s in STAGES if s[0] in STAGE_FLOW['land']], compute='_compute_stage_bars')
    stage_air = fields.Selection([s for s in STAGES if s[0] in STAGE_FLOW['air']], compute='_compute_stage_bars')
    log_ids = fields.One2many('aqua.stage.log', 'container_id', 'Stage History', readonly=True)
    is_arrived = fields.Boolean(compute='_compute_is_arrived', store=True, index=True)
    is_late = fields.Boolean(compute='_compute_delay', compute_sudo=True)
    delay_days = fields.Integer('Days After Due Date', compute='_compute_delay', compute_sudo=True)
    due_state = fields.Selection([
        ('arrived', 'Arrived'), ('late', 'Overdue'), ('waiting', 'Not Due Yet'),
    ], 'Status', compute='_compute_delay', compute_sudo=True)
    can_correct = fields.Boolean(compute='_compute_can_correct')

    clearance_no = fields.Char('Clearance No.', tracking=True)
    yard = fields.Char('Yard')
    charge_ids = fields.One2many('aqua.container.charge', 'container_id', 'Charges')
    charge_bill_ids = fields.One2many(
        'aqua.container.charge', 'container_id', 'Charges Bills', domain=[('amount', '>', 0)])
    charges = fields.Monetary('Total Charges', compute='_compute_charges_total', store=True)
    # Typed under the party that bills them; each one has its row in the charges.
    charges_clearance = fields.Monetary(
        'Clearance and Port Charges', compute='_compute_charges', inverse='_inverse_charges', store=True, tracking=True)
    charges_freight = fields.Monetary(
        'Freight Charges', compute='_compute_charges', inverse='_inverse_charges', store=True, tracking=True)
    charges_transport = fields.Monetary(
        'Inland Transport Charges', compute='_compute_charges', inverse='_inverse_charges', store=True, tracking=True)
    clearance_locked = fields.Boolean(compute='_compute_charges_locked')
    freight_locked = fields.Boolean(compute='_compute_charges_locked')
    transport_locked = fields.Boolean(compute='_compute_charges_locked')
    transport_partner_id = fields.Many2one('res.partner', 'Transport Company', tracking=True)
    transport_method = fields.Selection([('direct', 'Direct'), ('reefer', 'Reefer')], 'Transport Method')
    driver_name = fields.Char('Driver')
    driver_phone = fields.Char('Driver Phone')
    loading_date = fields.Date('Loading Date')
    diversion = fields.Char('Diverted To')
    customs_no = fields.Char('Customs Declaration No.', tracking=True, copy=False)
    customs_invoice_no = fields.Char('Customs Invoice No.')
    exit_date = fields.Date('Border Exit Date')
    clearance_invoice_no = fields.Char('Clearance Invoice No.')
    arrival_date = fields.Date('Warehouse Arrival', tracking=True)

    # ------------------------------------------------------------ status
    arrival_state = fields.Selection([
        ('not_arrived', 'Not Arrived'), ('arrived', 'Arrived'), ('received', 'Receipt Done'),
    ], 'Arrival Status', compute='_compute_arrival_state', store=True)
    payment_state = fields.Selection(
        PAYMENT_STATES, 'Supplier Payment Status', compute='_compute_payment', store=True, index=True,
        help='Taken from the vendor bill of the goods only, not from the expenses.')
    bill_state = fields.Selection(
        [('no_bill', 'No Bill')] + PAYMENT_STATES, 'Payment Status', compute='_compute_payment', store=True)
    stock_state = fields.Selection([
        ('pending', 'Pending'), ('received', 'Goods Received'), ('sold', 'Sold'), ('closed', 'Unit Closed'),
    ], 'Unit Status', compute='_compute_stock_state', store=True)
    is_received = fields.Boolean(copy=False, readonly=True)
    is_sold_out = fields.Boolean(copy=False, readonly=True)
    quantity = fields.Float(compute='_compute_quantity', store=True, digits='Product Unit')
    received_qty = fields.Float('Received Quantity', digits='Product Unit', readonly=True, copy=False)
    sorted_qty = fields.Float('Sorted Quantity', digits='Product Unit', readonly=True, copy=False)
    scrapped_qty = fields.Float('Damaged Quantity', digits='Product Unit', readonly=True, copy=False)
    sold_qty = fields.Float('Sold Quantity', digits='Product Unit', readonly=True, copy=False)
    remaining_qty = fields.Float('Remaining Quantity', digits='Product Unit', readonly=True, copy=False)

    # ------------------------------------------------------------ documents
    lot_ids = fields.One2many('stock.lot', 'aqua_container_id', 'Lots')
    analytic_account_id = fields.Many2one('account.analytic.account', 'Analytic Account', readonly=True, copy=False)
    receipt_ids = fields.One2many('stock.picking', 'aqua_container_id', 'Receipts')
    receipt_id = fields.Many2one('stock.picking', 'Receipt', compute='_compute_receipt_id')
    receipt_count = fields.Integer(compute='_compute_document_counts')
    bill_ids = fields.One2many('account.move', 'aqua_container_id', 'Vendor Bills')
    bill_id = fields.Many2one('account.move', 'Vendor Bill', compute='_compute_bill_id', compute_sudo=True)
    bill_count = fields.Integer(compute='_compute_document_counts')
    expense_ids = fields.One2many('account.move', 'aqua_expense_container_id', 'Expenses')
    expense_count = fields.Integer(compute='_compute_document_counts')
    sorting_ids = fields.One2many('mrp.production', 'aqua_container_id', 'Sorting Orders')
    sorted_move_ids = fields.Many2many('stock.move', string='Sorted Products', compute='_compute_sorted_move_ids')
    empty_sorting_ids = fields.Many2many(
        'mrp.production', string='Sorting Orders Without Products', compute='_compute_sorted_move_ids')
    sorting_count = fields.Integer(compute='_compute_document_counts')
    sale_line_ids = fields.One2many(
        'sale.order.line', 'aqua_container_id', 'Sales Details', domain=[('state', '=', 'sale')])
    sale_count = fields.Integer(compute='_compute_document_counts')
    next_action = fields.Selection([
        ('receipt', 'Create Receipt'), ('bill', 'Create Bill'), ('sorting', 'Create Sorting'),
    ], compute='_compute_next_action')
    note = fields.Html('Notes')
    attachment_ids = fields.Many2many('ir.attachment', string='Attachments')

    _consignment_unique = models.Constraint(
        'UNIQUE(company_id, consignment_no)', 'The consignment number must be unique.')

    # ------------------------------------------------------------ computes

    @api.model
    def _get_stages(self):
        return STAGES

    @api.model
    def _group_expand_stage(self, values, domain):
        """Show every stage of the transport type when only one type is displayed."""
        types = set(STAGE_FLOW)
        for condition in Domain(domain).iter_conditions():
            if condition.field_expr == 'transport_type' and condition.operator in ('=', 'in'):
                value = condition.value
                types &= set([value] if isinstance(value, str) else value)
        if len(types) == 1:
            return STAGE_FLOW[types.pop()]
        return values

    @api.depends('shipment_id.eta')
    def _compute_eta(self):
        for container in self:
            container.eta = container.shipment_id.eta

    @api.depends('shipment_id')
    def _compute_parties(self):
        # Later changes of the shipment order come through its write, to keep what was changed by hand.
        for container in self:
            for name in ('shipping_line_id', 'airline_id', 'broker_id'):
                container[name] = container.shipment_id[name]

    @api.depends('shipping_line_id', 'airline_id')
    def _compute_carrier_id(self):
        for container in self:
            container.carrier_id = container.shipping_line_id or container.airline_id

    @api.depends('stage', 'transport_type')
    def _compute_stage_bars(self):
        for container in self:
            for kind in STAGE_FLOW:
                container[f'stage_{kind}'] = container.stage if container.transport_type == kind else False

    @api.depends('stage')
    def _compute_is_arrived(self):
        for container in self:
            container.is_arrived = container.stage in FINAL_STAGES

    @api.depends('eta', 'arrival_date', 'is_arrived')
    def _compute_delay(self):
        today = fields.Date.context_today(self)
        for container in self:
            container.is_late = bool(container.eta and not container.is_arrived and container.eta < today)
            container.due_state = (
                'arrived' if container.is_arrived else 'late' if container.is_late else 'waiting')
            end = container.arrival_date if container.is_arrived else today if container.is_late else False
            container.delay_days = (end - container.eta).days if end and container.eta else 0

    @api.depends_context('uid')
    @api.depends('stock_state')
    def _compute_can_correct(self):
        is_manager = self.env.user.has_group('aqua_logistics.group_aqua_manager')
        for container in self:
            container.can_correct = is_manager and container.stock_state != 'closed'

    @api.depends('is_arrived', 'is_received')
    def _compute_arrival_state(self):
        for container in self:
            container.arrival_state = (
                'received' if container.is_received else 'arrived' if container.is_arrived else 'not_arrived')

    @api.depends('is_received', 'is_sold_out', 'shipment_id.is_closed')
    def _compute_stock_state(self):
        for container in self:
            if container.shipment_id.is_closed:
                container.stock_state = 'closed'
            elif container.is_sold_out:
                container.stock_state = 'sold'
            else:
                container.stock_state = 'received' if container.is_received else 'pending'

    @api.depends('bill_ids.state', 'bill_ids.payment_state', 'bill_ids.move_type', 'bill_ids.amount_residual')
    def _compute_payment(self):
        for container in self:
            bills = container.sudo().bill_ids.filtered(
                lambda m: m.state != 'cancel' and m.move_type == 'in_invoice')
            posted = bills.filtered(lambda m: m.state == 'posted')
            paid = posted.filtered(lambda m: m.payment_state in ('paid', 'in_payment', 'reversed'))
            if posted and posted == bills and paid == posted:
                state = 'paid'
            elif paid or posted.filtered(lambda m: m.payment_state == 'partial'):
                state = 'partial'
            else:
                state = 'not_paid'
            container.payment_state = state
            container.bill_state = state if bills else 'no_bill'

    @api.depends('line_ids.quantity')
    def _compute_quantity(self):
        for container in self:
            container.quantity = sum(container.line_ids.mapped('quantity'))

    @api.depends('receipt_ids.state')
    def _compute_receipt_id(self):
        for container in self:
            container.receipt_id = container.receipt_ids.filtered(lambda p: p.state != 'cancel').sorted('id')[:1]

    @api.depends('charge_ids.amount', 'charge_ids.kind')
    def _compute_charges(self):
        for container in self:
            amounts = {charge.kind: charge.amount for charge in container.charge_ids}
            for kind, _label in CHARGE_KINDS:
                container[f'charges_{kind}'] = amounts.get(kind, 0.0)

    @api.depends('sorting_ids.move_finished_ids', 'sorting_ids.product_id')
    def _compute_sorted_move_ids(self):
        """One row for each sorted product; an order still without products keeps its own row."""
        for container in self:
            sortings = container.sorting_ids.sorted('id', reverse=True)
            moves = self.env['stock.move']
            for sorting in sortings:
                moves += sorting.move_byproduct_ids.sorted('id')
            container.sorted_move_ids = moves
            container.empty_sorting_ids = sortings - moves.production_id

    def _inverse_charges(self):
        for container in self:
            amounts = {kind: container[f'charges_{kind}'] for kind, _label in CHARGE_KINDS}
            for charge in container.charge_ids:
                if container.currency_id.compare_amounts(charge.amount, amounts[charge.kind]):
                    charge.amount = amounts[charge.kind]

    @api.depends('charge_ids.amount')
    def _compute_charges_total(self):
        for container in self:
            container.charges = sum(container.charge_ids.mapped('amount'))

    @api.depends('charge_ids.bill_state')
    def _compute_charges_locked(self):
        for container in self:
            locked = container.charge_ids.filtered(lambda c: c.bill_state == 'posted').mapped('kind')
            for kind, _label in CHARGE_KINDS:
                container[f'{kind}_locked'] = kind in locked

    def write(self, vals):
        names = [name for name in PARTY_CHARGES if name in vals]
        if not names:
            return super().write(vals)
        before = {container: {name: container[name] for name in names} for container in self}
        had_partner = {charge: bool(charge.partner_id) for charge in self.charge_ids}
        result = super().write(vals)
        for container in self:
            for name in names:
                if container[name] == before[container][name]:
                    continue
                charge = container.charge_ids.filtered(lambda c: c.kind == PARTY_CHARGES[name])
                if not charge:
                    continue
                if charge.bill_state == 'posted':
                    raise UserError(_(
                        "The bill of these charges is confirmed. Reset it to draft first to change them."))
                # The draft bill moves to the new party.
                charge.partner_id = container[name]
                if charge.amount and charge.partner_id and not charge.bill_state and not had_partner[charge]:
                    charge._sync_bill()
        return result

    def _is_party_billed(self, name):
        self.ensure_one()
        return any(c.kind == PARTY_CHARGES[name] and c.bill_state == 'posted' for c in self.charge_ids)

    @api.depends('bill_ids.state')
    def _compute_bill_id(self):
        for container in self:
            container.bill_id = container.bill_ids.filtered(
                lambda m: m.state != 'cancel' and m.move_type == 'in_invoice').sorted('id')[:1]

    @api.depends('receipt_ids.state', 'bill_ids.state', 'expense_ids.state', 'sorting_ids.aqua_sorting_state', 'sale_line_ids')
    def _compute_document_counts(self):
        for container in self:
            documents = container.sudo()
            container.receipt_count = len(documents.receipt_ids.filtered(lambda p: p.state != 'cancel'))
            container.bill_count = len(documents.bill_ids.filtered(lambda m: m.state != 'cancel'))
            container.expense_count = len(documents.expense_ids.filtered(lambda m: m.state != 'cancel'))
            container.sorting_count = len(documents.sorting_ids.filtered(lambda s: s.aqua_sorting_state != 'cancel'))
            container.sale_count = len(documents.sale_line_ids.order_id)

    @api.depends('is_arrived', 'is_received', 'receipt_ids.state', 'bill_ids.state', 'sorting_ids.aqua_sorting_state')
    def _compute_next_action(self):
        for container in self:
            action = False
            if container.is_arrived and container.is_tracked and container.stock_state != 'closed':
                if not container.receipt_id:
                    action = 'receipt'
                elif container.is_received and not container.bill_id:
                    action = 'bill'
                elif container.is_received and container._get_product_to_sort():
                    action = 'sorting'
            container.next_action = action

    @api.depends('name', 'consignment_no')
    @api.depends_context('aqua_show_consignment', 'formatted_display_name', 'aqua_product_id', 'aqua_warehouse_id')
    def _compute_display_name(self):
        product = self.env['product.product'].browse(self.env.context.get('aqua_product_id') or [])
        warehouse = self.env['stock.warehouse'].browse(self.env.context.get('aqua_warehouse_id') or [])
        stock = {}
        if warehouse and self.env.context.get('formatted_display_name'):
            stock = self._get_sellable_stock(warehouse)
        for container in self:
            if not self.env.context.get('aqua_show_consignment'):
                container.display_name = container.name
                continue
            name = container.consignment_no
            if product and self.env.context.get('formatted_display_name'):
                available = container._get_available_by_container(product, warehouse).get(container._origin, 0.0)
                name = f'{name} \v--{available:,.2f}--'
            elif stock:
                name = f'{name} \v--{sum(stock.get(container._origin, {}).values()):,.2f}--'
            container.display_name = name

    # ------------------------------------------------------------ stages

    def _on_shipment_confirmed(self):
        self._create_charges()
        plan = self.env.ref('aqua_logistics.analytic_plan_consignment').sudo()
        for container in self:
            container.analytic_account_id = self.env['account.analytic.account'].sudo().create({
                'name': container.consignment_no,
                'plan_id': plan.id,
                'partner_id': container.partner_id.id,
                'company_id': container.company_id.id,
            })
            # The first stage is counted from the creation of the shipment order.
            self.env['aqua.stage.log'].sudo().create({
                'container_id': container.id,
                'transport_type': container.transport_type,
                'stage': 'new',
                'date_start': container.shipment_id.create_date,
            })

    def _create_charges(self):
        """One row for each type of charges; a truck has no freight bill of its own."""
        self.env['aqua.container.charge'].create([
            {'container_id': container.id, 'kind': kind}
            for container in self for kind, _label in CHARGE_KINDS
            if kind not in container.charge_ids.mapped('kind')
            and not (kind == 'freight' and container.transport_type == 'land')])

    def _load_charges(self):
        """Spread the confirmed charges over the sorted products, once the whole container is sorted."""
        for container in self.sudo():
            sortings = container.sorting_ids.filtered(lambda s: s.aqua_sorting_state == 'done')
            unsorted = container._get_unsorted_by_product()
            if not sortings or any(product.uom_id.compare(qty, 0.0) > 0 for product, qty in unsorted.items()):
                continue
            cost = self.env['stock.landed.cost'].sudo().with_company(container.company_id)
            lines = cost._aqua_get_expense_lines(container).filtered(
                lambda l: l.move_id in container.charge_ids.bill_id)
            if not lines:
                continue
            cost = cost.create({
                'target_model': 'manufacturing', 'mrp_production_ids': [Command.set(sortings.ids)]})
            cost._aqua_load_expense_lines(lines)
            cost.button_validate()

    def _get_customs_duplicates(self, number, shipment):
        """Units of other shipments registered with the same customs declaration."""
        return self.search([
            ('shipment_id', '!=', shipment.id),
            ('is_tracked', '=', True),
            '|', ('customs_no', '=', number), ('shipment_id.customs_no', '=', number),
        ])

    def action_next_stage(self):
        self.ensure_one()
        flow = STAGE_FLOW[self.transport_type]
        if not self.is_tracked:
            raise UserError(_("Confirm the shipment order first."))
        if self.stage == flow[-1]:
            return True
        if self.stage == 'at_border' and self.customs_no and not self.env.context.get('aqua_ignore_duplicate'):
            duplicates = self._get_customs_duplicates(self.customs_no, self.shipment_id)
            if duplicates:
                return self.env['aqua.notice']._open_duplicate(self.customs_no, duplicates, container_id=self.id)
        self._set_stage(flow[flow.index(self.stage) + 1])
        return True

    def _set_stage(self, stage):
        self.ensure_one()
        now = fields.Datetime.now()
        self.log_ids.sudo().filtered(lambda log: not log.date_end).date_end = now
        vals = {'stage': stage}
        if stage in FINAL_STAGES and not self.arrival_date:
            vals['arrival_date'] = fields.Date.context_today(self)
        self.write(vals)
        self.env['aqua.stage.log'].sudo().create({
            'container_id': self.id, 'transport_type': self.transport_type, 'stage': stage, 'date_start': now})

    @api.ondelete(at_uninstall=False)
    def _unlink_only_draft(self):
        if any(container.is_tracked for container in self):
            raise UserError(_("The units of a confirmed shipment cannot be deleted."))

    # ------------------------------------------------------------ stock

    def _get_lot(self, product):
        """Lot of the product for this container. Its number is the consignment number."""
        self.ensure_one()
        lot = self.sudo().lot_ids.filtered(lambda l: l.product_id == product)[:1]
        return lot or self.env['stock.lot'].sudo().create({
            'name': self.consignment_no,
            'product_id': product.id,
            'company_id': self.company_id.id,
            'aqua_container_id': self.id,
        })

    @api.model
    def _get_available_by_container(self, product, warehouse=None, location=None):
        """Quantity of the sorted product free to sell or move, by container (product unit)."""
        if not product:
            return {}
        domain = [
            ('product_id', '=', product.id),
            ('lot_id.aqua_container_id', '!=', False),
            ('location_id.usage', '=', 'internal'),
        ]
        if location:
            domain.append(('location_id', 'child_of', location.id))
        elif warehouse:
            domain.append(('location_id', 'child_of', warehouse.view_location_id.id))
        result = defaultdict(float)
        for lot, quantity, reserved in self.env['stock.quant'].sudo()._read_group(
                domain, ['lot_id'], ['quantity:sum', 'reserved_quantity:sum']):
            if product.uom_id.compare(quantity, reserved) > 0:
                result[lot.aqua_container_id.sudo(False)] += quantity - reserved
        return dict(sorted(result.items(), key=lambda item: item[0].id))

    @api.model
    def _get_sellable_stock(self, warehouse):
        """What the warehouse can sell: {container: {sorted product: free quantity}}."""
        if not warehouse:
            return {}
        result = defaultdict(lambda: defaultdict(float))
        for lot, quantity, reserved in self.env['stock.quant'].sudo()._read_group([
            ('lot_id.aqua_container_id', '!=', False),
            ('location_id.usage', '=', 'internal'),
            ('location_id', 'child_of', warehouse.view_location_id.id),
        ], ['lot_id'], ['quantity:sum', 'reserved_quantity:sum']):
            if lot.product_id.uom_id.compare(quantity, reserved) > 0:
                result[lot.aqua_container_id.sudo(False)][lot.product_id.sudo(False)] += quantity - reserved
        return {container: dict(products) for container, products in sorted(
            result.items(), key=lambda item: item[0].id)}

    def _get_unsorted_by_product(self):
        """Quantity of the shipment products still in the container (product unit). They are consumables, so
        it comes from the done stock moves of the container and not from the stock on hand."""
        self.ensure_one()
        result = defaultdict(float)
        inside = ('internal', 'transit')
        for line in self.env['stock.move.line'].sudo().search([
            ('move_id.aqua_container_id', '=', self._origin.id), ('lot_id', '=', False), ('state', '=', 'done'),
        ]):
            entering = line.location_dest_id.usage in inside
            if entering != (line.location_id.usage in inside):
                result[line.product_id.sudo(False)] += line.quantity_product_uom * (1 if entering else -1)
        return result

    def _get_unit_cost(self, product):
        """Cost of one unit of the shipment product in this container, from its own vendor bill."""
        self.ensure_one()
        receipts = self.env['stock.move'].sudo().search([
            ('aqua_container_id', '=', self._origin.id), ('product_id', '=', product.id), ('state', '=', 'done'),
            ('location_id.usage', '=', 'supplier')])
        quantity = sum(receipts.move_line_ids.mapped('quantity_product_uom'))
        return sum(receipts.mapped('value')) / quantity if quantity else 0.0

    def _refresh_quantities(self):
        """Read the quantities of each container again from the done stock moves."""
        for container in self.sudo():
            digits = self.env['decimal.precision'].precision_get('Product Unit')
            received = defaultdict(float)
            sold = scrapped = 0.0
            for line in self.env['stock.move.line'].sudo().search([
                ('state', '=', 'done'), '|', ('lot_id', 'in', container.lot_ids.ids),
                '&', ('lot_id', '=', False), ('move_id.aqua_container_id', '=', container.id),
            ]):
                quantity = line.quantity_product_uom
                source, dest = line.location_id.usage, line.location_dest_id.usage
                if source == 'supplier':
                    received[line.product_id] += quantity
                elif dest == 'supplier':
                    received[line.product_id] -= quantity
                if dest == 'customer':
                    sold += quantity
                elif source == 'customer':
                    sold -= quantity
                if line.move_id.is_scrap:
                    scrapped += quantity
            for product, lines in container.line_ids.grouped('product_id').items():
                left = received[product]
                for line in lines[:-1]:
                    share = min(left, line.uom_id._compute_quantity(line.quantity, product.uom_id))
                    line.received_qty = product.uom_id._compute_quantity(share, line.uom_id)
                    left -= share
                lines[-1].received_qty = product.uom_id._compute_quantity(left, lines[-1].uom_id)
            quants = self.env['stock.quant'].sudo().search([
                ('lot_id', 'in', container.lot_ids.ids), ('location_id.usage', 'in', ('internal', 'transit'))])
            remaining = sum(quants.mapped('quantity')) + sum(container._get_unsorted_by_product().values())
            total = sum(received.values())
            open_receipts = container.receipt_ids.filtered(lambda p: p.state not in ('done', 'cancel'))
            is_received = float_compare(total, 0.0, precision_digits=digits) > 0
            container.write({
                'received_qty': total,
                'sorted_qty': sum(
                    sorting.uom_id._compute_quantity(sorting.product_qty, sorting.product_id.uom_id)
                    for sorting in container.sorting_ids if sorting.aqua_sorting_state == 'done'),
                'scrapped_qty': scrapped,
                'sold_qty': sold,
                'remaining_qty': remaining,
                'is_received': is_received,
                'is_sold_out': is_received and not open_receipts
                    and float_is_zero(remaining, precision_digits=digits),
            })

    def _get_product_to_sort(self):
        """First product received in this container that is still waiting to be sorted."""
        self.ensure_one()
        for product in self.line_ids.product_id:
            if product.uom_id.compare(self._get_quantity_to_sort(product), 0.0) > 0:
                return product
        return self.env['product.product']

    def _get_quantity_to_sort(self, product, states=('draft', 'ready'), excluded=None):
        """A container can be sorted in several parts: what is not sorted yet nor on another sorting order."""
        self.ensure_one()
        planned = self.env['mrp.production'].sudo().search([
            ('aqua_container_id', '=', self._origin.id), ('product_id', '=', product.id),
            ('aqua_sorting_state', 'in', states), ('id', 'not in', excluded.ids if excluded else [])])
        return self._get_unsorted_by_product()[product] - sum(
            s.uom_id._compute_quantity(s.product_qty, product.uom_id) for s in planned)

    def _prepare_sorting_vals(self, product=None):
        self.ensure_one()
        product = product or self._get_product_to_sort()
        if not product:
            return {}
        warehouse = self.purchase_id.picking_type_id.warehouse_id
        location = self.receipt_id.location_dest_id or warehouse.lot_stock_id
        return {
            'aqua_container_id': self.id,
            'product_id': product.id,
            'product_qty': self._get_quantity_to_sort(product),
            'uom_id': product.uom_id.id,
            'company_id': self.company_id.id,
            'picking_type_id': warehouse.manu_type_id.id,
            'location_src_id': location.id,
            'location_dest_id': location.id,
            'origin': self.shipment_id.name,
        }

    # ------------------------------------------------------------ receipt, bill, sorting

    def action_create_receipt(self):
        self.ensure_one()
        if not self.is_arrived:
            raise UserError(_("The receipt is created after the arrival at the warehouse."))
        if self.receipt_id:
            return self.action_view_receipts()
        order = self.purchase_id
        self.line_ids.product_id._aqua_prepare_for_shipment(self.company_id)
        picking = self.env['stock.picking'].create({
            'picking_type_id': order.picking_type_id.id,
            'partner_id': order.partner_id.id,
            'location_id': order.partner_id.property_stock_supplier.id,
            'location_dest_id': order._get_destination_location(),
            'company_id': order.company_id.id,
            'aqua_container_id': self.id,
            'origin': order.name,
            'scheduled_date': self.arrival_date or fields.Datetime.now(),
        })
        for line in self.line_ids:
            purchase_line = line.purchase_line_id
            self.env['stock.move'].create({
                **purchase_line._prepare_stock_move_vals(
                    picking, purchase_line._get_stock_move_price_unit(), line.quantity, line.uom_id),
                'aqua_container_id': self.id,
                'origin': order.name,
            })
        picking.action_confirm()
        picking.action_assign()
        return self.action_view_receipts()

    def _link_order_bill(self):
        """A bill made from the purchase order belongs to its container when the order has only one."""
        for container in self.sudo():
            containers = container.purchase_id.aqua_shipment_ids.container_ids
            if containers != container or container.bill_ids.filtered(lambda m: m.state != 'cancel'):
                continue
            bills = container._get_unlinked_bills()
            if len(bills) != 1:
                continue
            bills.write({'aqua_container_id': container.id, 'aqua_purchase_type': container.purchase_id.aqua_purchase_type})
            distribution = container._get_analytic_distribution()
            for line in bills.invoice_line_ids.filtered(lambda l: l.purchase_line_id and not l.analytic_distribution):
                line.analytic_distribution = distribution
            if bills.state == 'posted':
                container.receipt_ids.move_ids.filtered(lambda m: m.state == 'done' and m.is_in)._set_value()

    def _get_unlinked_bills(self):
        """Bills of the ordered products that are not attached to any container."""
        return self.sudo().line_ids.purchase_line_id.invoice_lines.move_id.filtered(
            lambda m: m.move_type == 'in_invoice' and m.state != 'cancel' and not m.aqua_container_id)

    def action_create_bill(self):
        self.ensure_one()
        self._link_order_bill()
        if not self.bill_id and self._get_unlinked_bills():
            raise UserError(_(
                "%(order)s is already billed as a whole by %(bills)s. Cancel that bill first, then create one bill per "
                "container.", order=self.purchase_id.name,
                bills=', '.join(self._get_unlinked_bills().mapped('display_name'))))
        if self.bill_id:
            return self.action_view_bills()
        if not self.is_received:
            raise UserError(_("The vendor bill is created after the receipt, with the received quantity."))
        order = self.purchase_id
        invoice_lines = []
        for line in self.line_ids.filtered('received_qty'):
            vals = line.purchase_line_id._prepare_account_move_line()
            vals.update({
                'quantity': line.received_qty,
                'product_uom_id': line.uom_id.id,
                'analytic_distribution': self._get_analytic_distribution(),
            })
            invoice_lines.append(Command.create(vals))
        bill = self.env['account.move'].with_company(self.company_id).with_context(
            default_move_type='in_invoice').create({
                **order._prepare_invoice(),
                'ref': self.shipment_id.invoice_ref or order.partner_ref or False,
                'invoice_date': fields.Date.context_today(self),
                'aqua_container_id': self.id,
                'aqua_purchase_type': order.aqua_purchase_type,
                'invoice_line_ids': invoice_lines,
            })
        return bill._get_records_action()

    def _get_analytic_distribution(self):
        self.ensure_one()
        return {str(self.analytic_account_id.id): 100.0} if self.analytic_account_id else False

    def _open_sorting(self, product):
        """Continue the sorting order already started for the product, or start one."""
        self.ensure_one()
        started = self.sorting_ids.filtered(
            lambda s: s.product_id == product and s.aqua_sorting_state in ('draft', 'ready'))
        return started[:1]._get_records_action() if started else self.action_create_sorting(product)

    def _has_posted_bill(self):
        self.ensure_one()
        self._link_order_bill()
        return bool(self.sudo().bill_ids.filtered(lambda m: m.state == 'posted'))

    def action_create_sorting(self, product=None):
        self.ensure_one()
        vals = self._prepare_sorting_vals(product)
        if not vals or vals['product_qty'] <= 0:
            raise UserError(_("Nothing is left to sort in this container."))
        if not self._has_posted_bill():
            message = _("Confirm the vendor bill first, so its cost moves to the sorted products.")
            if self.bill_id:
                raise RedirectWarning(message, self.bill_id._get_records_action(), _("Open the Bill"))
            raise UserError(message)
        return self.env['mrp.production'].create(vals)._get_records_action()

    # ------------------------------------------------------------ smart buttons

    def action_view_shipment(self):
        return self.shipment_id._get_records_action()

    def action_view_purchase(self):
        return self.purchase_id._get_records_action()

    def action_view_receipts(self):
        return self.receipt_ids.filtered(lambda p: p.state != 'cancel')._get_records_action(name=_("Receipts"))

    def action_view_bills(self):
        return self.bill_ids.filtered(lambda m: m.state != 'cancel')._get_records_action(name=_("Vendor Bills"))

    def action_view_sortings(self):
        return self.sorting_ids.filtered(
            lambda s: s.aqua_sorting_state != 'cancel')._get_records_action(name=_("Sorting Orders"))

    def action_view_sales(self):
        return self.sale_line_ids.order_id._get_records_action(name=_("Sales Orders"))

    def action_view_expenses(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('aqua_logistics.action_container_expenses')
        action['name'] = action['display_name'] = _("Expenses: %s", self.consignment_no)
        action['domain'] = [('aqua_expense_container_id', '=', self.id)]
        action['context'] = {'default_move_type': 'in_invoice', 'default_aqua_expense_container_id': self.id}
        return action

    # ------------------------------------------------------------ reports

    @api.model
    def retrieve_arrivals_dashboard(self, domain):
        domain = Domain(domain or [])
        late = Domain([('is_arrived', '=', False), ('eta', '<', fields.Date.context_today(self))])
        return {
            'total': self.search_count(domain),
            'arrived': self.search_count(domain & Domain('is_arrived', '=', True)),
            'not_arrived': self.search_count(domain & Domain('is_arrived', '=', False)),
            'late': self.search_count(domain & late),
        }