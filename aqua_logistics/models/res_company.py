from odoo import models
from odoo.fields import Domain


class ResCompany(models.Model):
    _inherit = 'res.company'

    def get_inventory_value(self, at_date=None):
        """The goods received and not sorted yet are consumables, so Odoo leaves them out of the inventory value
        although their bill is on the stock account. Without them the stock closing would write them off."""
        value_by_account = super().get_inventory_value(at_date)
        domain = Domain([
            ('aqua_container_id', '!=', False), ('product_id.is_storable', '=', False), ('state', '=', 'done'),
            ('company_id', '=', self.id), '|', ('is_in', '=', True), ('is_out', '=', True)])
        if at_date:
            domain &= Domain('date', '<=', self._to_datetime_upper_bound(at_date))
        for product, value in self.env['stock.move'].sudo()._read_group(domain, ['product_id'], ['value:sum']):
            account = product.with_company(self)._get_product_accounts()['stock_valuation']
            if account:
                value_by_account[account] = value_by_account.get(account, 0.0) + value
        return value_by_account