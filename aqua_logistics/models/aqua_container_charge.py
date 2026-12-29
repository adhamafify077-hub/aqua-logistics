from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.fields import Command

CHARGE_KINDS = [
    ('clearance', 'Clearance and Port Charges'),
    ('freight', 'Freight Charges'),
    ('transport', 'Inland Transport Charges'),
]


class AquaContainerCharge(models.Model):
    """One kind of charges of a container, billed by its own party through one expense bill."""
    _name = 'aqua.container.charge'
    _description = 'Container Charge'
    _order = 'container_id, id'
    _rec_name = 'kind'

    container_id = fields.Many2one('aqua.container', required=True, index=True, ondelete='cascade')
    company_id = fields.Many2one(related='container_id.company_id', store=True)
    currency_id = fields.Many2one(related='company_id.currency_id')
    kind = fields.Selection(CHARGE_KINDS, 'Charge Type', required=True, readonly=True)
    amount = fields.Monetary('Amount')
    partner_id = fields.Many2one(
        'res.partner', 'Supplier', compute='_compute_partner_id', store=True, readonly=False)
    bill_id = fields.Many2one('account.move', 'Bill', readonly=True, copy=False, index='btree_not_null')
    bill_state = fields.Selection(
        [('draft', 'Draft'), ('posted', 'Posted')], compute='_compute_bill_state', compute_sudo=True)
    bill_status = fields.Selection(
        [('no_bill', 'No Bill'), ('draft', 'Draft'), ('not_paid', 'Not Paid'), ('partial', 'Partially Paid'),
         ('paid', 'Paid')], 'Bill Status', compute='_compute_bill_state', compute_sudo=True)

    _kind_unique = models.Constraint('UNIQUE(container_id, kind)', 'Each charge type appears once per container.')
    _amount_positive = models.Constraint('CHECK(amount >= 0)', 'The charges cannot be negative.')

    @api.depends('container_id.broker_id', 'container_id.carrier_id', 'container_id.transport_partner_id')
    def _compute_partner_id(self):
        """The broker and the shipping line come from the shipment order, the transporter from the container."""
        for charge in self:
            source = {
                'clearance': 'broker_id', 'freight': 'carrier_id', 'transport': 'transport_partner_id'}.get(charge.kind)
            partner = charge.container_id[source] if source else False
            if partner and not charge.bill_state:
                charge.partner_id = partner
            else:
                charge.partner_id = charge.partner_id

    @api.depends('bill_id.state', 'bill_id.payment_state')
    def _compute_bill_state(self):
        for charge in self:
            bill = charge.bill_id
            live = bill.state in ('draft', 'posted') and bill.payment_state != 'reversed'
            charge.bill_state = bill.state if live else False
            charge.bill_status = (
                'no_bill' if not live else 'draft' if bill.state == 'draft'
                else 'paid' if bill.payment_state in ('paid', 'in_payment')
                else 'partial' if bill.payment_state == 'partial' else 'not_paid')

    def write(self, vals):
        if self.env.context.get('aqua_from_charge_bill') or not {'amount', 'partner_id'} & set(vals):
            return super().write(vals)
        before = {charge: (charge.amount, charge.partner_id) for charge in self}
        result = super().write(vals)
        self.container_id.invalidate_recordset(['charge_bill_ids'])
        for charge in self.filtered(lambda c: before[c] != (c.amount, c.partner_id)):
            charge._sync_bill()
        return result

    def _sync_bill(self):
        """The draft bill follows what is typed on the container; a confirmed bill never changes."""
        self.ensure_one()
        if self.bill_state == 'posted':
            raise UserError(_("The bill of these charges is confirmed. Reset it to draft first to change them."))
        if not self.amount:
            if self.bill_state:
                self.bill_id.sudo().button_cancel()
        elif not self.partner_id:
            if self.bill_state:
                raise UserError(_("Choose who bills these charges."))
        elif not self.bill_state:
            self._create_bill()
        else:
            bill = self.bill_id.sudo()
            line = bill.invoice_line_ids.filtered(lambda l: l.display_type == 'product')
            if len(line) != 1:
                raise UserError(_("The bill of these charges has several lines. Change the amount in the bill itself."))
            if bill.partner_id != self.partner_id:
                bill.partner_id = self.partner_id
            if line.price_unit != self.amount:
                line.price_unit = self.amount

    def _create_bill(self):
        self.ensure_one()
        container = self.container_id
        self.bill_id = self.env['account.move'].sudo().with_company(self.company_id).create({
            'move_type': 'in_invoice',
            'partner_id': self.partner_id.id,
            'invoice_date': fields.Date.context_today(self),
            'currency_id': self.currency_id.id,
            'aqua_expense_container_id': container.id,
            'invoice_line_ids': [Command.create({
                'product_id': self.env.ref(f'aqua_logistics.expense_{self.kind}').id,
                'quantity': 1.0,
                'price_unit': self.amount,
                'analytic_distribution': container._get_analytic_distribution(),
            })],
        })

    def action_confirm_bill(self):
        self.ensure_one()
        self.bill_id.action_post()
        return True

    def action_pay_bill(self):
        self.ensure_one()
        return self.bill_id.action_register_payment()

    def action_open_bill(self):
        self.ensure_one()
        if not self.bill_state:
            if not self.amount:
                raise UserError(_("Enter the amount first."))
            if not self.partner_id:
                raise UserError(_("Choose who bills these charges."))
            self._create_bill()
        return self.bill_id.sudo(False)._get_records_action()
