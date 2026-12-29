from datetime import timedelta

from odoo import fields
from odoo.exceptions import RedirectWarning, UserError
from odoo.fields import Command
from odoo.tests import Form, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon


@tagged('post_install', '-at_install')
class TestLogisticsCycle(AccountTestInvoicingCommon):
    _test_user_groups = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.user.group_ids += (
            cls.env.ref('aqua_logistics.group_aqua_manager')
            + cls.env.ref('stock.group_stock_manager')
            + cls.env.ref('purchase.group_purchase_manager')
            + cls.env.ref('mrp.group_mrp_manager')
            + cls.env.ref('sales_team.group_sale_manager'))
        cls.company = cls.env.company
        Warehouse = cls.env['stock.warehouse']
        cls.incoming = Warehouse.search([('company_id', '=', cls.company.id)], limit=1)
        cls.boba = Warehouse.create({'name': 'BOBA', 'code': 'BOBA', 'company_id': cls.company.id})
        Partner = cls.env['res.partner']
        cls.vendor = Partner.create({'name': 'Dalian Fruits', 'is_company': True})
        cls.line_msc, cls.broker, cls.customer = Partner.create([
            {'name': 'MSC'}, {'name': 'Broker'}, {'name': 'Customer'}])
        Product = cls.env['product.product']
        cls.apple = Product.create({'name': 'Apple Box', 'type': 'consu'})
        cls.grades = Product.create([{'name': f'Apple {size}', 'type': 'consu'} for size in ('88', '100', '113', 'B')])
        cls.tax15 = cls.env['account.tax'].create({
            'name': 'VAT 15', 'amount': 15.0, 'type_tax_use': 'sale', 'company_id': cls.company.id})

    # ------------------------------------------------------------ helpers

    def _order(self, transport='sea', lines=None, vendor=None):
        order = self.env['purchase.order'].create({
            'partner_id': (vendor or self.vendor).id,
            'aqua_purchase_type': 'import',
            'aqua_transport_type': transport,
            'picking_type_id': self.incoming.in_type_id.id,
            'order_line': [Command.create({
                'product_id': product.id, 'product_qty': qty, 'price_unit': price, 'tax_ids': [Command.clear()],
            }) for product, qty, price in (lines or [(self.apple, 3528, 50.0)])],
        })
        order.button_confirm()
        self.assertEqual(order.state, 'purchase')
        self.assertFalse(order.picking_ids, 'An import order is received per container')
        order.action_aqua_create_shipment()
        return order.aqua_shipment_ids

    def _sea_shipment(self, quantities=(1176, 1300, 1052), **vals):
        shipment = self._order(lines=[(self.apple, sum(quantities), 50.0)])
        shipment.write({
            'bl_number': 'MEDU123', 'shipping_line_id': self.line_msc.id, 'broker_id': self.broker.id,
            'eta': fields.Date.today(), 'invoice_ref': 'INV-77', 'unit_count': len(quantities), **vals})
        shipment.action_generate_units()
        for container, quantity in zip(shipment.container_ids.sorted('number'), quantities):
            container.unit_no = f'MSCU{container.id}'
            container.line_ids.quantity = quantity
        return shipment

    def _arrive(self, container):
        for _step in range(10):
            if container.is_arrived:
                break
            self.assertIs(container.action_next_stage(), True)
        self.assertTrue(container.is_arrived)

    def _receive(self, container):
        container.action_create_receipt()
        picking = container.receipt_id
        self.assertEqual(picking.move_ids.quantity, container.quantity)
        picking.move_ids.picked = True
        picking.button_validate()
        self.assertEqual(picking.state, 'done')

    def _bill(self, container):
        container.action_create_bill()
        container.bill_id.action_post()
        return container.bill_id

    def _sort(self, container, quantities=(392, 320, 408, 56)):
        container.action_create_sorting()
        sorting = container.sorting_ids.sorted('id')[-1]
        sorting.product_qty = sum(quantities)
        with Form(sorting) as form:
            for product, quantity in zip(self.grades, quantities):
                if quantity:
                    with form.move_byproduct_ids.new() as line:
                        line.product_id = product
                        line.product_uom_qty = quantity
        self.assertEqual(sorting.aqua_difference, 0)
        sorting.action_confirm()
        self.assertEqual((sorting.state, sorting.aqua_sorting_state), ('confirmed', 'ready'))
        self.assertFalse(sorting.move_raw_ids.lot_ids, 'The shipment product has no lot')
        self.assertIs(sorting.button_mark_done(), True)
        self.assertEqual((sorting.state, sorting.aqua_sorting_state), ('done', 'done'))
        self.assertEqual(sorting.move_finished_ids, sorting.move_byproduct_ids, 'Only the grades are produced')
        self.assertEqual(sorting.move_finished_ids.lot_ids.mapped('name'), [container.consignment_no] * len(
            sorting.move_finished_ids))
        return sorting

    def _expense(self, container, amounts):
        bill = self.env['account.move'].create({
            'move_type': 'in_invoice', 'partner_id': self.broker.id, 'invoice_date': fields.Date.today(),
            'aqua_expense_container_id': container.id,
            'invoice_line_ids': [Command.create({
                'product_id': self.env.ref(f'aqua_logistics.{name}').id, 'price_unit': amount,
                'tax_ids': [Command.clear()],
            }) for name, amount in amounts],
        })
        bill.action_post()
        return bill

    def _land(self, sorting):
        sorting.action_aqua_create_landed_cost()
        cost = sorting.aqua_landed_cost_ids.sorted('id')[-1]
        cost.button_validate()
        self.assertEqual(cost.state, 'done')
        return cost

    def _pay(self, move):
        self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=move.ids).create({})._create_payments()

    def _sale(self, lines, warehouse=None):
        return self.env['sale.order'].create({
            'partner_id': self.customer.id,
            'warehouse_id': (warehouse or self.incoming).id,
            'order_line': [Command.create({
                'product_id': product.id, 'aqua_container_id': container.id if container else False,
                'product_uom_qty': quantity, 'price_unit': price, 'tax_ids': [Command.set(self.tax15.ids)],
            }) for product, container, quantity, price in lines],
        })

    def _deliver(self, order):
        for picking in order.picking_ids.filtered(lambda p: p.state not in ('done', 'cancel')):
            picking.move_ids.picked = True
            picking.button_validate()
            self.assertEqual(picking.state, 'done')

    def _lot_cost(self, container, product):
        return container.lot_ids.filtered(lambda l: l.product_id == product).standard_price

    def _sort_whole(self, container):
        """One grade only: the container is sold as it came."""
        return self._sort(container, (container.received_qty,))

    def _balance(self, account):
        return sum(self.env['account.move.line'].search([
            ('account_id', '=', account.id), ('parent_state', '=', 'posted')]).mapped('balance'))

    def _report(self, container):
        self.env.flush_all()
        self.env['aqua.container.report'].invalidate_model()
        rows = self.env['aqua.container.report'].search([('container_id', '=', container.id)])
        return {row.product_id: row for row in rows}

    # ------------------------------------------------------------ the approved cycle

    def test_full_sea_cycle(self):
        shipment = self._sea_shipment()
        containers = shipment.container_ids.sorted('number')
        self.assertEqual(containers.mapped('name'), [f'{shipment.purchase_id.name}-0{i}' for i in (1, 2, 3)])
        self.assertEqual(len(set(containers.mapped('consignment_no'))), 3)
        self.assertRegex(containers[0].consignment_no, r'^VEN-\d{4}/00001$')
        self.assertIs(shipment.action_confirm(), True)
        self.assertEqual(shipment.state, 'incoming')
        first, second, third = containers
        self.assertFalse(first.next_action)
        for container in containers:
            self._arrive(container)
            self.assertEqual(container.next_action, 'receipt')
            self._receive(container)
        self.assertEqual(shipment.state, 'received')
        self.assertEqual(shipment.arrival_state, 'done')
        self.assertEqual(shipment.line_ids.mapped('received_qty'), [1176, 1300, 1052])
        # The shipment product is a consumable: no stock, no lot
        self.assertFalse(self.apple.is_storable or self.apple.tracking or self.apple.lot_valuated)
        self.assertFalse(self.env['stock.lot'].search([('product_id', '=', self.apple.id)]))
        self.assertFalse(self.env['stock.quant'].search([
            ('product_id', '=', self.apple.id), ('location_id.usage', '=', 'internal')]))
        self.assertEqual(first.remaining_qty, 1176)

        # Bill before sorting
        self.assertEqual(first.next_action, 'bill')
        with self.assertRaises(UserError):
            first.action_create_sorting()
        bill = self._bill(first)
        self.assertEqual(bill.amount_untaxed, 58800)
        self.assertEqual(bill.invoice_line_ids.quantity, 1176)
        self.assertEqual(first._get_unit_cost(self.apple), 50.0)
        stock_account = self.apple.categ_id.with_company(self.company).property_stock_valuation_account_id \
            or self.company.account_stock_valuation_id
        self.assertEqual(bill.invoice_line_ids.account_id, stock_account, 'The cost waits on the stock account')
        self._pay(bill)
        self.assertEqual(first.payment_state, 'paid')
        self.assertEqual(shipment.payment_state, 'partial')
        for container in (second, third):
            self._bill(container)
        self.assertFalse(self.env['account.move'].browse(second.bill_id.id).duplicated_ref_ids)

        # Sorting
        self.assertEqual(first.next_action, 'sorting')
        sorting = self._sort(first)
        self.assertFalse(first.next_action)
        for product in self.grades:
            self.assertAlmostEqual(self._lot_cost(first, product), 50.0)
        self.assertEqual(first.remaining_qty, 1176)
        self.assertAlmostEqual(self._balance(stock_account), 3528 * 50, 2, 'Sorting posts nothing')
        self.assertAlmostEqual(self.company.get_inventory_value()[stock_account], 3528 * 50, 2)

        # Expenses then landed costs: 50.00 becomes 53.40
        self._expense(first, [('expense_freight', 2400), ('expense_clearance', 900), ('expense_transport', 700)])
        self.assertEqual(first.payment_state, 'paid', 'Expenses must not change the vendor payment status')
        self.env.flush_all()
        cost = self._land(sorting)
        self.assertEqual(cost.amount_total, 4000)
        self.assertEqual(len(cost.cost_lines), 3)
        self.assertTrue(all(cost.cost_lines.mapped('aqua_vendor_bill_id')))
        for product in self.grades:
            self.assertAlmostEqual(self._lot_cost(first, product), 50 + 4000 / 1176, 2)
        self.assertAlmostEqual(cost.valuation_adjustment_lines[0].aqua_unit_before, 50.0)
        self.assertAlmostEqual(cost.valuation_adjustment_lines[0].aqua_unit_after, 53.40, 2)
        # The same expenses cannot be loaded twice
        sorting.action_aqua_create_landed_cost()
        again = sorting.aqua_landed_cost_ids.sorted('id')[-1]
        self.assertFalse(again.cost_lines)
        again.unlink()

        # Scrap 16
        loss = self.env['stock.location'].search([('usage', '=', 'inventory'), ('company_id', '=', self.company.id)], limit=1)
        loss.valuation_account_id = self.company_data['default_account_expense'].copy({'name': 'Damaged Goods'})
        g88, g100, g113, gb = self.grades
        lot = first.lot_ids.filtered(lambda l: l.product_id == g100)
        scrap = self.env['stock.move'].create({
            'product_id': g100.id, 'product_uom_qty': 16, 'is_scrap': True, 'uom_id': g100.uom_id.id,
            'location_id': self.incoming.lot_stock_id.id,
            'location_dest_id': loss.id,
            'move_line_ids': [Command.create({
                'product_id': g100.id, 'lot_id': lot.id, 'quantity': 16, 'uom_id': g100.uom_id.id,
                'location_id': self.incoming.lot_stock_id.id,
                'location_dest_id': loss.id})],
        })
        scrap.action_scrap()
        self.assertEqual(scrap.state, 'done')
        self.assertEqual(scrap.aqua_container_id, first)
        self.assertEqual(first.scrapped_qty, 16)

        # Transfer to the sales warehouse
        transfer_form = Form(self.env['aqua.transfer'])
        transfer_form.location_id = self.incoming.lot_stock_id
        transfer_form.location_dest_id = self.boba.lot_stock_id
        transfer_form.container_ids.add(first)
        transfer = transfer_form.save()
        self.assertEqual(sum(transfer.line_ids.mapped('quantity')), 1160)
        self.assertRegex(transfer.name, r'^IT/\d{4}/\d\d/\d\d/\d{4}$')
        transfer.action_send()
        transfer.action_approve()
        self.assertEqual(transfer.picking_id.state, 'done')
        self.assertEqual(self.env['aqua.container']._get_available_by_container(g88, self.boba), {first: 392})

        # Sale of a part, then a late expense split between stock and cost of sales
        order = self._sale([(g88, first, 392, 62), (g100, first, 100, 60)], self.boba)
        order.action_confirm()
        self._deliver(order)
        order._create_invoices().action_post()
        cost_before = self._lot_cost(first, g100)
        self._expense(first, [('expense_transport', 1300)])
        late = self._land(sorting)
        by_product = late.valuation_adjustment_lines.grouped('product_id')
        self.assertEqual(by_product[g88].aqua_left_qty, 0)
        self.assertAlmostEqual(by_product[g88].aqua_to_stock, 0)
        self.assertAlmostEqual(by_product[g88].aqua_to_cogs, 1300 * 392 / 1176, 2)
        self.assertEqual(by_product[g113].aqua_left_qty, 408)
        self.assertAlmostEqual(by_product[g113].aqua_to_cogs, 0)
        self.assertEqual(by_product[g100].aqua_left_qty, 204)
        self.assertGreater(self._lot_cost(first, g100), cost_before)

        # Sell the rest and invoice
        order2 = self._sale([(g100, first, 204, 60), (g113, first, 408, 58), (gb, first, 56, 45)], self.boba)
        order2.action_confirm()
        self._deliver(order2)
        self.assertEqual(first.remaining_qty, 0)
        self.assertEqual(first.stock_state, 'sold')
        self.assertEqual(shipment.state, 'received', 'Two containers are still in stock')
        order2._create_invoices().action_post()
        for invoice in (order | order2).invoice_ids:
            self.assertEqual(invoice.aqua_payment_kind, 'credit')
            for line in invoice.invoice_line_ids:
                self.assertEqual(line.analytic_distribution, {str(first.analytic_account_id.id): 100.0})
        self.assertAlmostEqual(order.amount_total, (392 * 62 + 100 * 60) * 1.15, 2)

        # Statement
        rows = self._report(first)
        self.assertEqual(set(rows), set(self.grades), 'The unsorted product is fully consumed')
        self.assertEqual(rows[g100].received_qty, 320)
        self.assertEqual(rows[g100].sorted_qty, 320)
        self.assertEqual(rows[g100].scrapped_qty, 16)
        self.assertEqual(rows[g100].sold_qty, 304)
        self.assertEqual(rows[g100].remaining_qty, 0)
        self.assertAlmostEqual(rows[g100].amount_sold, 304 * 60)
        self.assertAlmostEqual(rows[g100].price_unit, 60)
        self.assertAlmostEqual(sum(row.expenses for row in rows.values()), 5300, 2)
        self.assertAlmostEqual(rows[g88].amount_net, 392 * 62 - rows[g88].expenses, 2)

        # The two other containers are sorted into one product, sold, then the shipment closes
        with self.assertRaises(UserError):
            shipment.action_close()
        with self.assertRaisesRegex(UserError, 'Apple Box'):
            self._sale([(self.apple, second, 1300, 55)]).action_confirm()
        self._sort_whole(second)
        self._sort_whole(third)
        order3 = self._sale([(g88, second, 1300, 55), (g88, third, 1052, 55)])
        order3.action_confirm()
        self._deliver(order3)
        self.assertEqual(shipment.state, 'sold')
        # Everything left the stock: its valuation account is back to zero
        values = self.env['stock.quant'].search([
            ('product_id', 'in', (self.apple | self.grades).ids), ('location_id.usage', '=', 'internal'),
            ('quantity', '!=', 0)])
        self.assertFalse(values)
        order3._create_invoices().action_post()
        self.assertAlmostEqual(self._balance(stock_account), 0.0, 1)
        self.assertAlmostEqual(self.company.get_inventory_value().get(stock_account, 0.0), 0.0, 1)
        shipment.action_close()
        self.assertEqual(shipment.state, 'closed')
        self.assertEqual(set(containers.mapped('stock_state')), {'closed'})
        for method in ('action_open_trace', 'action_open_settlement', 'action_open_sales_statement'):
            action = getattr(shipment, method)()
            self.assertTrue(self.env[action['res_model']].search_count(action['domain']))

    def test_land_two_products(self):
        orange = self.env['product.product'].create({'name': 'Orange', 'type': 'consu'})
        shipment = self._order('land', [(self.apple, 300, 10.0), (orange, 200, 20.0)])
        self.assertTrue(shipment.eta, 'The date of a land shipment comes from the purchase order')
        shipment.write({'border_id': self.env['aqua.border'].create({'name': 'Halat Ammar'}).id, 'unit_count': 2})
        shipment.action_generate_units()
        one, two = shipment.container_ids.sorted('number')
        one.unit_no, two.unit_no = 'T-1', 'T-2'
        for container, apples, oranges in ((one, 100, 200), (two, 200, 0)):
            for line in container.line_ids:
                line.quantity = apples if line.product_id == self.apple else oranges
        self.assertIs(shipment.action_confirm(), True)
        self.assertEqual(len(two.line_ids), 1, 'Products that are not in the truck are removed')
        self._arrive(one)
        self.assertEqual(one.log_ids.mapped('stage'), ['new', 'at_border', 'left_border', 'arrived'])
        one.action_create_receipt()
        self.assertEqual(sorted(one.receipt_id.move_ids.mapped('quantity')), [100, 200])
        one.receipt_id.move_ids.picked = True
        one.receipt_id.button_validate()
        bill = self._bill(one)
        self.assertEqual(bill.amount_untaxed, 100 * 10 + 200 * 20)
        self.assertEqual((one._get_unit_cost(self.apple), one._get_unit_cost(orange)), (10, 20))
        self.assertEqual(one._get_quantity_to_sort(orange), 200)
        self.assertEqual(shipment.arrival_state, 'partial')

    def test_air_cycle(self):
        shipment = self._order('air', [(self.apple, 80, 12.0)])
        shipment.write({'airline_id': self.line_msc.id, 'eta': fields.Date.today() - timedelta(days=3)})
        shipment.action_generate_units()
        waybill = shipment.container_ids
        self.assertEqual(waybill.quantity, 80, 'A single unit takes the whole order')
        waybill.unit_no = '065-1234'
        waybill.line_ids.pallets = 4
        shipment.action_confirm()
        self.assertTrue(waybill.is_late)
        self.assertEqual(waybill.delay_days, 3)
        self._arrive(waybill)
        self.assertEqual(waybill.stage, 'delivered')
        self.assertEqual(waybill.due_state, 'arrived')
        self._receive(waybill)
        self.assertEqual(waybill.arrival_state, 'received')

    # ------------------------------------------------------------ messages

    def test_missing_and_mismatch(self):
        shipment = self._sea_shipment(quantities=(100, 100), bl_number=False)
        shipment.container_ids.sorted('number')[1].unit_no = False
        notice = self.env['aqua.notice'].browse(shipment.action_confirm()['res_id'])
        self.assertEqual(notice.kind, 'missing')
        self.assertEqual(notice.missing_fields, 'bl_number')
        self.assertEqual(notice.line_ids.unit_id, shipment.container_ids.sorted('number')[1])
        shipment.container_ids[0].line_ids.quantity = 90
        # Completed in the dialog, then the next problem opens its own notice.
        with Form(notice) as form:
            form.bl_number = 'BL'
            with form.line_ids.edit(0) as line:
                line.value = ' X '
        notice = self.env['aqua.notice'].browse(notice.action_complete()['res_id'])
        self.assertEqual((shipment.bl_number, notice.shipment_id), ('BL', shipment))
        self.assertIn('X', shipment.container_ids.mapped('unit_no'))
        self.assertEqual(notice.kind, 'mismatch')
        self.assertEqual((notice.line_ids.quantity, notice.line_ids.available), (200, 190))
        self.assertEqual(shipment.state, 'draft')

    def test_complete_land_and_air_in_the_dialog(self):
        border = self.env['aqua.border'].create({'name': 'Test Border'})
        land = self._order('land', [(self.apple, 80, 12.0)])
        land.action_generate_units()
        self.assertTrue(land.missing_note)
        notice = self.env['aqua.notice'].browse(land.action_confirm()['res_id'])
        self.assertEqual((notice.missing_fields, len(notice.line_ids)), ('border_id', 1))
        with Form(notice) as form:
            form.border_id = border
            with form.line_ids.edit(0) as line:
                line.value = 'T-1'
        self.assertEqual(notice.action_complete()['type'], 'ir.actions.act_window_close')
        self.assertEqual((land.state, land.border_id, land.container_ids.unit_no), ('incoming', border, 'T-1'))
        self.assertFalse(land.missing_note)
        air = self._order('air', [(self.apple, 80, 12.0)])
        air.unit_count = 2
        air.action_generate_units()
        notice = self.env['aqua.notice'].browse(air.action_confirm()['res_id'])
        self.assertEqual((notice.missing_fields, len(notice.line_ids)), ('airline_id,eta', 4))
        with Form(notice) as form:
            form.airline_id = self.line_msc
            form.eta = fields.Date.today()
            for index in range(4):
                with form.line_ids.edit(index) as line:
                    if index < 2:
                        line.value = f'065-{index}'
                    else:
                        line.quantity = 40
        notice.action_complete()
        self.assertEqual((air.state, air.container_ids.mapped('quantity')), ('incoming', [40, 40]))
        with self.assertRaises(UserError):
            air.line_ids[0].quantity = 50

    def test_duplicate_customs_number(self):
        first = self._sea_shipment(quantities=(10,), customs_no='D-1')
        self.assertIs(first.action_confirm(), True)
        second = self._sea_shipment(quantities=(10,), customs_no='D-1')
        notice = self.env['aqua.notice'].browse(second.action_confirm()['res_id'])
        self.assertEqual(notice.kind, 'duplicate')
        self.assertEqual(notice.action_open_previous()['res_id'], first.container_ids.id)
        notice.action_continue()
        self.assertEqual(second.state, 'incoming')

    def test_sale_container_rules(self):
        shipment = self._sea_shipment(quantities=(100, 60))
        shipment.action_confirm()
        one, two = shipment.container_ids.sorted('number')
        for container in (one, two):
            self._arrive(container)
            self._receive(container)
            self._bill(container)
            self._sort_whole(container)
        order = self._sale([(self.grades[0], False, 130, 20)])
        with self.assertRaises(UserError):
            order.action_confirm()
        dialog = order.with_context(aqua_dialog=True)
        self.assertEqual(self.env['aqua.notice'].browse(dialog.action_confirm()['res_id']).kind, 'sale_missing')
        order.order_line.aqua_container_id = one
        notice = self.env['aqua.notice'].browse(dialog.action_confirm()['res_id'])
        self.assertEqual(notice.kind, 'sale_short')
        notice.action_split()
        self.assertEqual(order.order_line.mapped('product_uom_qty'), [100, 30])
        self.assertEqual(order.order_line.aqua_container_id, one | two)
        self.assertEqual(order.order_line.mapped('price_unit'), [20, 20])
        order.order_line[1].product_uom_qty = 500
        self.assertEqual(self.env['aqua.notice'].browse(dialog.action_confirm()['res_id']).kind, 'sale_none')
        order.order_line[1].product_uom_qty = 30
        self.assertIs(dialog.action_confirm(), True)
        self.assertEqual(len(order.picking_ids.move_ids), 2)
        for move in order.picking_ids.move_ids:
            self.assertEqual(move.lot_ids.aqua_container_id, move.aqua_container_id)
            self.assertEqual(move.quantity, move.product_uom_qty)
        self._deliver(order)
        self.assertEqual((one.sold_qty, two.sold_qty), (100, 30))
        # A second order cannot take what is already sold
        self.assertEqual(self.env['aqua.container']._get_available_by_container(self.grades[0]), {two: 30})

    def test_reverse_sorting_and_late_bill(self):
        shipment = self._sea_shipment(quantities=(1176,))
        shipment.action_confirm()
        container = shipment.container_ids
        self._arrive(container)
        self._receive(container)
        self._bill(container)
        sorting = self._sort(container)
        sorting.action_aqua_reverse()
        self.assertEqual(sorting.aqua_sorting_state, 'cancel')
        self.assertEqual(container.remaining_qty, 1176)
        self.assertAlmostEqual(container._get_unit_cost(self.apple), 50.0)
        self.assertEqual(container.next_action, 'sorting')
        self.assertEqual(self._report(container)[self.apple].remaining_qty, 1176)
        self.assertEqual(self._report(container)[self.apple].received_qty, 1176)
        again = self._sort(container)
        self.assertAlmostEqual(self._lot_cost(container, self.grades[0]), 50.0)
        rows = self._report(container)
        self.assertEqual(rows[self.grades[0]].sorted_qty, 392)
        self.assertNotIn(self.apple, rows)
        self.assertEqual(again.state, 'done')

    def test_sorting_in_parts(self):
        """One container sorted by several orders, while another container holds the same product."""
        shipment = self._sea_shipment(quantities=(1000, 500))
        shipment.action_confirm()
        container, other = shipment.container_ids.sorted('number')
        for unit in (container, other):
            self._arrive(unit)
            self._receive(unit)
            self._bill(unit)
        first = self._sort(container, (300, 100))
        self.assertEqual(container.next_action, 'sorting')
        self.assertEqual(container.remaining_qty, 1000)
        container.action_create_sorting()
        second = container.sorting_ids - first
        self.assertEqual(second.product_qty, 600, 'The next order proposes what is left')
        self.assertFalse(container.next_action, 'The rest is on a draft order')
        second.move_byproduct_ids = [
            Command.create({'product_id': self.grades[0].id, 'product_uom_qty': 550}),
            Command.create({'product_id': self.grades[2].id, 'product_uom_qty': 40})]
        with self.assertRaises(UserError):
            second.action_confirm()
        second.move_byproduct_ids[1].product_uom_qty = 50
        second.action_confirm()
        # The counted quantities differ from the plan
        second.move_byproduct_ids[0].quantity = 540
        second.move_byproduct_ids[1].quantity = 60
        second.button_mark_done()
        self.assertEqual(second.state, 'done')
        self.assertEqual(second.move_byproduct_ids.mapped('quantity'), [540, 60])
        self.assertAlmostEqual(sum(second.move_byproduct_ids.mapped('cost_share')), 100)
        rows = self._report(container)
        self.assertEqual({p: r.sorted_qty for p, r in rows.items()}, {
            self.grades[0]: 840, self.grades[1]: 100, self.grades[2]: 60})
        self.assertAlmostEqual(self._lot_cost(container, self.grades[2]), 50.0)
        self.assertEqual(container._get_quantity_to_sort(self.apple), 0)
        self.assertEqual(other._get_quantity_to_sort(self.apple), 500)
        self.assertEqual(shipment.purchase_id.aqua_sorting_count, 2)
        # Expenses on both orders are shared by quantity
        self._expense(container, [('expense_freight', 1000)])
        cost = self.env['stock.landed.cost'].create({
            'target_model': 'manufacturing', 'mrp_production_ids': [Command.set((first | second).ids)]})
        cost.action_aqua_load_expenses()
        cost.button_validate()
        for product in self.grades[:3]:
            self.assertAlmostEqual(self._lot_cost(container, product), 51.0, 2)
        with self.assertRaises(UserError):
            first.action_aqua_reverse()

    def test_sorting_from_the_app(self):
        """New in the sorting app: choosing the container fills the order."""
        shipment = self._sea_shipment(quantities=(200,))
        shipment.action_confirm()
        container = shipment.container_ids
        self._arrive(container)
        self._receive(container)
        self._bill(container)
        form = Form(self.env['mrp.production'])
        form.aqua_container_id = container
        self.assertEqual((form.product_id, form.product_qty), (self.apple, 200))
        with form.move_byproduct_ids.new() as line:
            line.product_id = self.grades[0]
            line.product_uom_qty = 200
        sorting = form.save()
        self.assertEqual(sorting.location_src_id, self.incoming.lot_stock_id)
        self.assertEqual(len(sorting.move_finished_ids), 1)
        sorting.action_confirm()
        sorting.action_cancel()
        self.assertEqual((sorting.state, container.next_action), ('cancel', 'sorting'))

        # A sorting list proposes the grades and their quantities
        self.env['mrp.bom'].create({
            'product_tmpl_id': self.apple.product_tmpl_id.id, 'product_qty': 100,
            'byproduct_ids': [Command.create({'product_id': product.id, 'product_qty': quantity})
                              for product, quantity in zip(self.grades, (60, 40))]})
        container.action_create_sorting()
        sorting = container.sorting_ids.sorted('id')[-1]
        self.assertEqual(sorting.move_finished_ids.mapped('product_uom_qty'), [120, 80])
        self.assertEqual(sorting.move_finished_ids.product_id, self.grades[:2])
        sorting.action_confirm()
        sorting.button_mark_done()
        self.assertEqual((sorting.state, container.remaining_qty), ('done', 200))
        # Aqua's Unbuild screen reverses it as well
        unbuild = self.env['mrp.unbuild'].with_context(sorting.button_unbuild()['context']).create({})
        unbuild.action_unbuild()
        self.assertEqual(sorting.aqua_sorting_state, 'cancel')
        self.assertEqual(container._get_quantity_to_sort(self.apple), 200)

    def test_receipt_shortage(self):
        """The vendor bill and the sorting follow the received quantity."""
        shipment = self._sea_shipment(quantities=(100,))
        shipment.action_confirm()
        container = shipment.container_ids
        self._arrive(container)
        container.action_create_receipt()
        picking = container.receipt_id
        picking.move_ids.quantity = 96
        picking.move_ids.picked = True
        result = picking.button_validate()
        if isinstance(result, dict):
            self.env[result['res_model']].with_context(result['context']).browse(
                result.get('res_id')).process_cancel_backorder()
        self.assertEqual(picking.state, 'done')
        self.assertEqual(container.received_qty, 96)
        self.assertEqual(self._bill(container).amount_untaxed, 96 * 50)
        self.assertEqual(container._get_unit_cost(self.apple), 50)

    def test_shipment_product_is_consumable(self):
        """Track Inventory is switched off on the purchase order, and every container keeps its own cost."""
        fresh = self.env['product.product'].create({'name': 'Pear Box', 'is_storable': True})
        shipment = self._order(lines=[(fresh, 100, 10.0), (fresh, 100, 30.0)])
        self.assertFalse(fresh.is_storable)
        shipment.write({'bl_number': 'B', 'shipping_line_id': self.line_msc.id, 'broker_id': self.broker.id,
                        'eta': fields.Date.today(), 'invoice_ref': 'I', 'unit_count': 2})
        shipment.action_generate_units()
        one, two = shipment.container_ids.sorted('number')
        for container, quantities in ((one, (100, 0)), (two, (0, 100))):
            container.unit_no = f'U{container.id}'
            for line, quantity in zip(container.line_ids.sorted('id'), quantities):
                line.quantity = quantity
        self.assertIs(shipment.action_confirm(), True)
        for container in (one, two):
            self._arrive(container)
            self._receive(container)
            self._bill(container)
        self._sort(one, (60, 40))
        self._sort(two, (0, 100))
        self.assertAlmostEqual(self._lot_cost(one, self.grades[0]), 10)
        self.assertAlmostEqual(self._lot_cost(one, self.grades[1]), 10)
        self.assertAlmostEqual(self._lot_cost(two, self.grades[1]), 30)
        self.assertAlmostEqual(sum(one.sorting_ids.move_raw_ids.mapped('value')), -1000)
        self.assertAlmostEqual(sum(two.sorting_ids.move_raw_ids.mapped('value')), -3000)
        # The bill is corrected after the sorting: only the sorted products of that container follow
        bill = one.bill_id
        bill.button_draft()
        bill.invoice_line_ids.filtered('product_id').price_unit = 12
        bill.action_post()
        self.assertAlmostEqual(self._lot_cost(one, self.grades[0]), 12)
        self.assertAlmostEqual(self._lot_cost(one, self.grades[1]), 12)
        self.assertAlmostEqual(self._lot_cost(two, self.grades[1]), 30)
        # A sorted product cannot be bought on a shipment, nor a shipment product be a result of sorting
        with self.assertRaises(UserError):
            self._order(lines=[(self.grades[0], 10, 5.0)])
        with self.assertRaises(UserError):
            fresh._aqua_prepare_for_consignment(self.company)

    def test_bill_from_purchase_order(self):
        """The bill made from the purchase order reaches the container, and is never made twice."""
        shipment = self._sea_shipment(quantities=(1000,))
        shipment.action_confirm()
        container = shipment.container_ids
        order = shipment.purchase_id
        with self.assertRaises(UserError):
            order.action_create_invoice()
        self._arrive(container)
        self._receive(container)
        order.action_create_invoice()
        self.assertEqual((len(container.bill_ids), container.bill_ids.amount_untaxed), (1, 50000))
        # A bill that lost its container, as the ones made before this link existed
        bill = container.bill_ids
        bill.action_post()
        bill.aqua_container_id = False
        container.invalidate_recordset()
        self.assertEqual(container.next_action, 'bill')
        container.action_create_bill()
        self.assertEqual((container.bill_ids, len(order.order_line.invoice_lines.move_id)), (bill, 1))
        self.assertAlmostEqual(container._get_unit_cost(self.apple), 50.0)
        bill.aqua_container_id = False
        # New sorting order from the sorting screen: the container fills the product and the quantity
        form = Form(self.env['mrp.production'])
        form.aqua_container_id = container
        self.assertEqual((form.product_id, form.product_qty), (self.apple, 1000))
        for grade in self.grades[:2]:
            with form.move_byproduct_ids.new() as line:
                line.product_id = grade
                line.product_uom_qty = 500
        self.assertEqual(form.product_qty, 1000)
        sorting = form.save()
        self.assertEqual(sorting.product_qty, 1000)
        sorting.action_confirm()
        sorting.button_mark_done()
        self.assertEqual(container.bill_ids, bill)
        self.assertEqual(sorting.move_finished_ids.mapped('value'), [25000, 25000])

    def test_sort_from_shipment(self):
        """Bill and sort the received containers without leaving the shipment order."""
        shipment = self._sea_shipment(quantities=(600, 400))
        shipment.action_confirm()
        one, two = shipment.container_ids.sorted('number')
        line_one, line_two = one.line_ids, two.line_ids
        self.assertFalse(shipment.next_step)
        self._arrive(one)
        self._receive(one)
        self.assertEqual((line_one.next_step, line_two.next_step, shipment.next_step), ('bill', False, 'bill'))
        shipment.action_create_bills()
        self.assertFalse(two.bill_ids)
        self.assertEqual(shipment.next_step, 'sorting')
        with self.assertRaises(RedirectWarning):
            shipment.action_sort()
        self.assertFalse(one.sorting_ids, 'Nothing is started before the bill is confirmed')
        one.bill_id.action_post()
        sorting = self.env['mrp.production'].browse(shipment.action_sort()['res_id'])
        self.assertEqual((sorting.aqua_container_id, sorting.product_id, sorting.product_qty), (one, self.apple, 600))
        self.assertEqual(line_one.action_sort()['res_id'], sorting.id, 'The started order is opened again')
        self._arrive(two)
        self._receive(two)
        two.action_create_bill()
        two.bill_id.action_post()
        action = shipment.action_sort()
        self.assertEqual(self.env['aqua.shipment.line'].search(action['domain']), line_one | line_two)
        sorting.move_byproduct_ids = [Command.create({
            'product_id': self.grades[0].id, 'product_uom_qty': 600, 'uom_id': self.apple.uom_id.id})]
        sorting.action_confirm()
        sorting.button_mark_done()
        self.assertEqual((line_one.next_step, line_two.next_step), (False, 'sorting'))
        self.assertEqual(sorting.move_finished_ids.lot_ids.name, one.consignment_no)
        self.assertEqual(shipment.sorting_count, 1)
        self.assertEqual((one.sorted_move_ids.product_id, one.sorted_move_ids.aqua_sorted_qty), (self.grades[0], 600))
        self.assertFalse(one.empty_sorting_ids)
        self.assertFalse(two.sorted_move_ids)
        started = self.env['mrp.production'].browse(shipment.action_sort()['res_id'])
        self.assertEqual(two.empty_sorting_ids, started, 'An order without products stays visible')
        started.move_byproduct_ids = [Command.create({
            'product_id': grade.id, 'product_uom_qty': 200, 'uom_id': grade.uom_id.id}) for grade in self.grades[:2]]
        started.action_confirm()
        started.button_mark_done()
        self.assertEqual(two.sorted_move_ids.mapped(lambda m: (m.product_id, m.aqua_to_sort_qty, m.aqua_sorted_qty)), [
            (self.grades[0], 400, 200), (self.grades[1], 400, 200)])

    def test_charges(self):
        """Three types of charges, one draft bill each on its own party, spread on the sorted products."""
        shipment = self._sea_shipment(quantities=(1000,))
        shipment.action_confirm()
        container = shipment.container_ids
        clearance, freight, transport = container.charge_ids
        self.assertEqual(container.charge_ids.mapped('kind'), ['clearance', 'freight', 'transport'])
        self.assertEqual((clearance.partner_id, freight.partner_id), (self.broker, self.line_msc))
        self.assertFalse(transport.partner_id)
        with self.assertRaises(UserError):
            clearance.action_open_bill()
        clearance.amount = 1000
        bill = clearance.bill_id
        self.assertEqual((bill.state, bill.partner_id, bill.amount_untaxed), ('draft', self.broker, 1000))
        self.assertEqual((bill.aqua_expense_container_id, container.expense_count), (container, 1))
        # Another amount changes the same draft; no amount, no bill
        clearance.amount = 1200
        self.assertEqual((clearance.bill_id, bill.amount_untaxed, container.expense_count), (bill, 1200, 1))
        clearance.amount = 0
        self.assertEqual((bill.state, clearance.bill_state, container.expense_count), ('cancel', False, 0))
        clearance.amount = 1000
        bill = clearance.bill_id
        transport.amount = 300
        self.assertFalse(transport.bill_id, 'The transporter is not known yet')
        transport.partner_id = self.customer
        self.assertEqual(transport.bill_id.partner_id, self.customer)
        # The amount corrected in the bill comes back to the container, which is then locked
        bill.invoice_line_ids.write({'price_unit': 1100, 'tax_ids': [Command.clear()]})
        bill.action_post()
        self.assertEqual((clearance.amount, container.charges, container.charges_transport), (1100, 1400, 300))
        with self.assertRaises(UserError):
            clearance.amount = 5
        # Confirmed before the sorting: loaded with it
        self._arrive(container)
        self._receive(container)
        self._bill(container)
        self.assertEqual(container.payment_state, 'not_paid')
        self._sort(container, quantities=(600, 0, 0, 0))
        costs = self.env['stock.landed.cost'].search([('mrp_production_ids.aqua_container_id', '=', container.id)])
        self.assertFalse(costs, 'Loaded when the whole container is sorted')
        sorting = self._sort(container, quantities=(0, 400, 0, 0))
        costs = sorting.aqua_landed_cost_ids
        self.assertEqual((costs.state, costs.amount_total), ('done', 1100))
        self.assertEqual(sum(costs.valuation_adjustment_lines.filtered(
            lambda l: l.product_id == self.grades[0]).mapped('additional_landed_cost')), 660)
        with self.assertRaises(UserError):
            bill.button_draft()
        # Confirmed after the sorting: loaded at once, and only once
        transport.bill_id.action_post()
        costs = sorting.aqua_landed_cost_ids
        self.assertEqual(sorted(costs.mapped('amount_total')), [300, 1100])

    def test_charges_typed_under_their_party(self):
        shipment = self._sea_shipment(quantities=(1000,))
        shipment.action_confirm()
        container = shipment.container_ids
        self.assertFalse(container.charge_bill_ids)
        with Form(container) as form:
            form.charges_clearance = 1000
            form.charges_freight = 500
        bills = container.charge_bill_ids
        self.assertEqual(bills.mapped(lambda c: (c.kind, c.amount, c.partner_id, c.bill_status)), [
            ('clearance', 1000, self.broker, 'draft'), ('freight', 500, self.line_msc, 'draft')])
        self.assertEqual(container.charges, 1500)
        with Form(container) as form:
            form.transport_partner_id = self.customer
            form.charges_transport = 300
        transport = container.charge_bill_ids[-1]
        self.assertEqual((transport.kind, transport.bill_id.partner_id), ('transport', self.customer))
        container.transport_partner_id = self.vendor
        self.assertEqual(transport.bill_id.partner_id, self.vendor, 'The draft bill follows the company')
        container.charges_transport = 0
        self.assertEqual(container.charge_bill_ids.mapped('kind'), ['clearance', 'freight'])
        freight = container.charge_bill_ids[1]
        freight.action_confirm_bill()
        self.assertEqual((freight.bill_status, container.freight_locked, container.clearance_locked), (
            'not_paid', True, False))
        with self.assertRaises(UserError):
            container.charges_freight = 900
        action = freight.action_pay_bill()
        self.assertEqual(action['res_model'], 'account.payment.register')
        self._pay(freight.bill_id)
        self.assertEqual(freight.bill_status, 'paid')

    def test_parties_of_a_container(self):
        shipment = self._sea_shipment(quantities=(600, 400))
        shipment.action_confirm()
        one, two = shipment.container_ids.sorted('number')
        self.assertEqual((one.shipping_line_id, one.broker_id), (self.line_msc, self.broker))
        one.write({'charges_clearance': 1000, 'charges_freight': 500})
        clearance, freight = one.charge_bill_ids
        with Form(one) as form:
            form.shipping_line_id = self.customer
            form.broker_id = self.vendor
            form.charges_clearance = 900
        self.assertEqual((freight.partner_id, freight.bill_id.partner_id), (self.customer, self.customer))
        self.assertEqual((clearance.bill_id.partner_id, clearance.bill_id.amount_untaxed), (self.vendor, 900))
        self.assertEqual((one.carrier_id, two.carrier_id, shipment.shipping_line_id), (
            self.customer, self.line_msc, self.line_msc), 'Only this container changes')
        # The shipment order reaches the containers that were not changed by hand.
        shipment.shipping_line_id = self.broker
        self.assertEqual((one.shipping_line_id, two.shipping_line_id), (self.customer, self.broker))
        self.assertIn(one.name, shipment.message_ids[0].body)
        # A confirmed bill keeps its party.
        freight.action_confirm_bill()
        with self.assertRaises(UserError):
            one.shipping_line_id = self.line_msc
        two.charges_freight = 200
        two.charge_bill_ids.action_confirm_bill()
        shipment.shipping_line_id = self.line_msc
        self.assertEqual((two.shipping_line_id, two.charge_bill_ids.partner_id), (self.broker, self.broker))
        # Without a bill the charge only changes its party.
        clearance.bill_id.button_cancel()
        one.broker_id = self.broker
        self.assertEqual((clearance.partner_id, clearance.bill_status), (self.broker, 'no_bill'))

    def test_sale_line_choices(self):
        def stocked(vendor, *contents):
            shipment = self._order(vendor=vendor, lines=[(self.apple, sum(map(sum, contents)), 50.0)])
            shipment.write({'bl_number': 'B', 'shipping_line_id': self.line_msc.id, 'eta': fields.Date.today(),
                            'unit_count': len(contents)})
            shipment.action_generate_units()
            for container, quantities in zip(shipment.container_ids.sorted('number'), contents):
                container.unit_no = f'U{container.id}'
                container.line_ids.quantity = sum(quantities)
            shipment.action_confirm()
            for container, quantities in zip(shipment.container_ids.sorted('number'), contents):
                self._arrive(container)
                self._receive(container)
                self._bill(container)
                self._sort(container, quantities)
            return shipment.container_ids.sorted('number')
        other = self.env['res.partner'].create({'name': 'Other Supplier', 'supplier_rank': 1})
        one, two = stocked(self.vendor, (300, 100), (50,))
        three = stocked(other, (0, 0, 70))
        g1, g2, g3 = self.grades[:3]
        with Form(self.env['sale.order']) as form:
            form.partner_id = self.customer
            form.warehouse_id = self.incoming
            self.assertFalse(form.aqua_no_stock)
            with form.order_line.new() as line:  # from the container
                self.assertEqual(line.aqua_available_container_ids[:], (one | two | three))
                line.aqua_container_id = one
                self.assertEqual(line.aqua_supplier_id, self.vendor)
                self.assertEqual(line.aqua_available_product_ids[:], g1 | g2)
                line.product_id = g2
                self.assertEqual(line.aqua_container_id, one)
            with form.order_line.new() as line:  # from the supplier
                line.aqua_supplier_id = self.vendor
                self.assertFalse(line.aqua_container_id)
                self.assertEqual(line.aqua_available_container_ids[:], one | two)
                line.aqua_container_id = two
                self.assertEqual(line.product_id, g1, 'The only product is filled')
                line.aqua_supplier_id = other
                self.assertEqual((line.aqua_container_id, line.product_id), (three, g3))
            with form.order_line.new() as line:  # from the product
                line.product_id = g1
                self.assertFalse(line.aqua_container_id)
                self.assertEqual(line.aqua_available_container_ids[:], one | two)
                line.product_id = g3
                self.assertEqual((line.aqua_container_id, line.aqua_supplier_id), (three, other))
                self.assertEqual(line.aqua_available_product_ids[:], g1 | g2 | g3, 'The product can still change')
                line.product_id = g2
                self.assertEqual(line.aqua_container_id, one)
        order = form.record
        self.assertEqual(order.order_line.aqua_supplier_id, self.vendor | other)
        # Another warehouse keeps only what it holds.
        transfer = self.env['stock.quant'].sudo().search([
            ('lot_id.aqua_container_id', '=', one.id), ('product_id', '=', g2.id), ('location_id.usage', '=', 'internal')])
        self.env['stock.quant']._update_available_quantity(g2, transfer.location_id, -40, lot_id=transfer.lot_id)
        self.env['stock.quant']._update_available_quantity(g2, self.boba.lot_stock_id, 40, lot_id=transfer.lot_id)
        order.order_line = [Command.create({'display_type': 'line_note', 'name': 'Note'})]
        with Form(order) as form:
            form.warehouse_id = self.boba
        lines = order.order_line.filtered(lambda l: not l.display_type)
        self.assertEqual(lines.mapped(lambda l: (l.product_id, l.aqua_container_id)), [(g2, one), (g2, one)])
        self.assertEqual(len(order.order_line), 3, 'The note stays')
        names = one.with_context(
            aqua_show_consignment=True, formatted_display_name=True, aqua_warehouse_id=self.boba.id).display_name
        self.assertIn('40.00', names)
        name = g2.product_tmpl_id.with_context(
            formatted_display_name=True, aqua_sale_warehouse_id=self.boba.id).display_name
        self.assertIn('40.00', name)
        empty = self.env['stock.warehouse'].create({'name': 'Empty', 'code': 'EMP'})
        with Form(order) as form:
            form.warehouse_id = empty
            self.assertTrue(form.aqua_no_stock)
        self.assertEqual(order.order_line.mapped('display_type'), ['line_note'])

    def test_charges_of_a_truck(self):
        shipment = self._order(transport='land')
        shipment.container_ids._create_charges()
        shipment.unit_count = 1
        shipment.action_generate_units()
        shipment.container_ids._create_charges()
        self.assertEqual(shipment.container_ids.charge_ids.mapped('kind'), ['clearance', 'transport'])
    def test_reports_and_dashboard(self):
        shipment = self._sea_shipment(quantities=(10, 20), eta=fields.Date.today() - timedelta(days=5))
        shipment.action_confirm()
        one = shipment.container_ids.sorted('number')[0]
        self._arrive(one)
        domain = [('shipment_id', '=', shipment.id)]
        self.assertEqual(
            self.env['aqua.container'].retrieve_arrivals_dashboard(domain),
            {'total': 2, 'arrived': 1, 'not_arrived': 1, 'late': 1})
        self.env.flush_all()
        party = self.env['aqua.party.report'].search([('container_id', 'in', shipment.container_ids.ids)])
        self.assertEqual((sum(party.mapped('arrived')), sum(party.mapped('late'))), (1, 1))
        stages = self.env['aqua.stage.report'].search([('container_id', '=', one.id)])
        self.assertEqual(set(stages.mapped('stage')), {'new', 'sailing', 'at_port', 'cleared', 'in_transit'})

    def test_local_purchase_unchanged(self):
        product = self.env['product.product'].create({'name': 'Cartons', 'is_storable': True})
        order = self.env['purchase.order'].create({
            'partner_id': self.vendor.id, 'aqua_purchase_type': 'local',
            'order_line': [Command.create({'product_id': product.id, 'product_qty': 5, 'price_unit': 2})]})
        order.button_confirm()
        self.assertEqual(len(order.picking_ids), 1)
        self.assertFalse(order.aqua_shipment_ids)
        self.assertFalse(product.tracking)
        sale = self.env['sale.order'].create({
            'partner_id': self.customer.id,
            'order_line': [Command.create({
                'product_id': self.env['product.product'].create({'name': 'Service', 'type': 'service'}).id})]})
        self.assertIs(sale.action_confirm(), True)
