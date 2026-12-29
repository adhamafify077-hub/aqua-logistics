from odoo import fields, models


class ResPartner(models.Model):
    _inherit = 'res.partner'

    aqua_vendor_code = fields.Char('Vendor Code', copy=False, index='btree_not_null')
    aqua_last_consignment = fields.Integer('Last Consignment Number', copy=False, readonly=True)

    def _aqua_next_consignment(self):
        """Return the next consignment number of the vendor, e.g. VEN-0001/00001."""
        self.ensure_one()
        vendor = self.commercial_partner_id.sudo()
        self.env.cr.execute('SELECT id FROM res_partner WHERE id = %s FOR UPDATE', [vendor.id])
        vendor.invalidate_recordset(['aqua_last_consignment', 'aqua_vendor_code'])
        if not vendor.aqua_vendor_code:
            vendor.aqua_vendor_code = self.env['ir.sequence'].sudo().next_by_code('aqua.vendor.code')
        vendor.aqua_last_consignment += 1
        return f'{vendor.aqua_vendor_code}/{vendor.aqua_last_consignment:05d}'