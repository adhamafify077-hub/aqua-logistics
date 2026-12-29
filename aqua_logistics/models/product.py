from odoo import _, api, models
from odoo.exceptions import UserError


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    @api.depends_context('aqua_sale_warehouse_id', 'aqua_sale_container_id')
    def _compute_display_name(self):
        super()._compute_display_name()
        self._aqua_add_sellable_quantity()

    def _aqua_add_sellable_quantity(self):
        """The list of a sales order line shows the free quantity beside each product."""
        context = self.env.context
        if not context.get('aqua_sale_warehouse_id') or not context.get('formatted_display_name'):
            return
        stock = self.env['aqua.container']._get_sellable_stock(
            self.env['stock.warehouse'].browse(context['aqua_sale_warehouse_id']))
        container = self.env['aqua.container'].browse(context.get('aqua_sale_container_id') or [])
        for record in self:
            products = record._origin if record._name == 'product.product' else record._origin.product_variant_ids
            available = sum(
                quantity for holder, content in stock.items() if not container or holder == container
                for product, quantity in content.items() if product in products)
            if available:
                record.display_name = f'{record.display_name} \v--{available:,.2f}--'


class ProductProduct(models.Model):
    _inherit = 'product.product'

    @api.depends_context('aqua_sale_warehouse_id', 'aqua_sale_container_id')
    def _compute_display_name(self):
        super()._compute_display_name()
        self.env['product.template']._aqua_add_sellable_quantity.__func__(self)

    def _aqua_filter_shipment_products(self):
        """Products bought on shipments, as opposed to the products obtained by sorting them."""
        lines = self.env['aqua.shipment.line'].sudo().search([('product_id', 'in', self.ids)])
        return self & lines.product_id

    def _aqua_prepare_for_shipment(self, company):
        """The shipment product is a consumable: its stock is not tracked, only the products obtained by
        sorting it are. Its bill is posted to the stock account, because its cost moves to them."""
        for product in self.filtered(lambda p: p.type == 'consu').with_company(company).sudo():
            template = product.product_tmpl_id
            if product.is_storable:
                if self.env['stock.move'].sudo().search_count([
                        ('product_id', '=', product.id), ('state', '!=', 'cancel')], limit=1):
                    raise UserError(_(
                        "Inventory is tracked for %s and it already has stock moves. The product bought on a "
                        "shipment must be a consumable without inventory tracking: use another product.",
                        product.display_name))
                template.is_storable = False
            accounts = product._get_product_accounts()
            if not product.categ_id or product.cost_method != 'average' or product.valuation != 'real_time' \
                    or accounts['expense'] != accounts['stock_valuation']:
                template.categ_id = self.env['product.category']._aqua_shipment_category(company)
                accounts = product._get_product_accounts()
                if accounts['expense'] != accounts['stock_valuation']:
                    template.with_company(company).property_account_expense_id = accounts['stock_valuation']

    def _aqua_prepare_for_consignment(self, company):
        """The sorted products are tracked and valued per consignment: the lot carries
        the consignment number, so every container keeps its own cost."""
        for product in self._aqua_filter_shipment_products():
            raise UserError(_(
                "%s is a shipment product. Choose the sorted product (size or grade) instead.", product.display_name))
        for product in self.filtered(lambda p: p.type == 'consu').with_company(company).sudo():
            category_ok = product.categ_id and product.cost_method == 'average'
            if product.is_storable and product.tracking == 'lot' and product.lot_valuated and category_ok:
                continue
            has_stock = self.env['stock.quant'].sudo().search_count([
                ('product_id', '=', product.id),
                ('location_id.usage', 'in', ('internal', 'transit')),
                ('quantity', '!=', 0),
            ], limit=1)
            if has_stock:
                raise UserError(_(
                    "Product %s already has stock without a consignment number. Empty its stock, or use another "
                    "product, before adding it to a shipment.", product.display_name))
            template = product.product_tmpl_id
            if not category_ok:
                template.categ_id = self.env['product.category']._aqua_consignment_category(company)
            if not template.is_storable:
                template.is_storable = True
            if template.tracking != 'lot':
                template.tracking = 'lot'
            if not template.lot_valuated:
                template.lot_valuated = True


class ProductCategory(models.Model):
    _inherit = 'product.category'

    def _aqua_shipment_category(self, company):
        """Same valuation as the sorted products, with the stock account as expense account."""
        category = self._aqua_consignment_category(company, 'aqua_logistics.product_category_shipment')
        account = category.property_stock_valuation_account_id or company.account_stock_valuation_id
        if category.property_account_expense_categ_id != account:
            category.property_account_expense_categ_id = account
        return category

    def _aqua_consignment_category(self, company, xmlid='aqua_logistics.product_category_consignment'):
        """Category of the consignment goods: average cost, posted in real time."""
        category = self.env.ref(xmlid).sudo().with_company(company)
        if category.property_cost_method != 'average':
            category.property_cost_method = 'average'
        if category.property_valuation != 'real_time':
            category.property_valuation = 'real_time'
        return category