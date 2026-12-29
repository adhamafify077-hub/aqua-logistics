from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    """The single amount of charges becomes one row for each type. No bill is created for the old amounts."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    containers = env['aqua.container'].search([('is_tracked', '=', True)])
    cr.execute("SELECT id, charges_before FROM aqua_container WHERE charges_before > 0")
    amounts = dict(cr.fetchall())
    containers._create_charges()
    for charge in containers.charge_ids.filtered(lambda c: c.kind == 'clearance' and c.container_id.id in amounts):
        charge.with_context(aqua_from_charge_bill=True).amount = amounts[charge.container_id.id]
    cr.execute("ALTER TABLE aqua_container DROP COLUMN charges_before")
