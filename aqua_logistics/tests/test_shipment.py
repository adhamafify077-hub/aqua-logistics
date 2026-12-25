from odoo import Command
from odoo.exceptions import UserError, ValidationError
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestAquaShipment(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.vendor = cls.env['res.partner'].create({
            'name': 'Aqua Logistics Test Vendor',
            'supplier_rank': 1,
        })
        cls.product = cls.env['product.product'].create({
            'name': 'Aqua Logistics Test Product',
            'detailed_type': 'product',
            'purchase_ok': True,
            'uom_id': cls.env.ref('uom.product_uom_unit').id,
            'uom_po_id': cls.env.ref('uom.product_uom_unit').id,
        })

    def setUp(self):
        super().setUp()
        self.purchase_order = self.env['purchase.order'].create({
            'partner_id': self.vendor.id,
            'order_line': [Command.create({
                'product_id': self.product.id,
                'product_qty': 10,
                'price_unit': 5,
            })],
        })
        self.purchase_order.button_confirm()
        self.order_line = self.purchase_order.order_line

    def test_quantity_must_match_purchase_order(self):
        shipment = self.env['aqua.logistics.shipment'].create({
            'purchase_order_id': self.purchase_order.id,
            'unit_count': 2,
        })
        shipment.action_generate_units()
        shipment.unit_ids[0].line_ids = [Command.create({
            'order_line_id': self.order_line.id,
            'quantity': 4,
        })]
        shipment.unit_ids[1].line_ids = [Command.create({
            'order_line_id': self.order_line.id,
            'quantity': 5,
        })]

        with self.assertRaises(ValidationError):
            shipment.action_confirm()

        shipment.unit_ids[1].line_ids.write({'quantity': 6})
        shipment.action_confirm()
        self.assertEqual(shipment.state, 'confirmed')
        with self.assertRaises(UserError):
            shipment.unit_ids[0].line_ids.write({'quantity': 3})

    def test_tracking_advances_shipment_after_all_units_arrive(self):
        shipment = self.env['aqua.logistics.shipment'].create({
            'purchase_order_id': self.purchase_order.id,
            'unit_count': 1,
        })
        shipment.action_generate_units()
        shipment.unit_ids.line_ids = [Command.create({
            'order_line_id': self.order_line.id,
            'quantity': 10,
        })]
        shipment.action_confirm()

        unit = shipment.unit_ids
        unit.tracking_number = 'AQUA-TEST-1'
        for _stage in range(5):
            unit.action_advance_tracking()

        self.assertEqual(unit.state, 'arrived')
        self.assertEqual(shipment.state, 'arrived')
        self.assertEqual(len(unit.stage_history_ids), 6)
        self.assertEqual(
            len(unit.stage_history_ids.filtered('ended_at')),
            5,
        )

    def test_duplicate_customs_reference_is_flagged_without_blocking(self):
        shipment = self.env['aqua.logistics.shipment'].create({
            'purchase_order_id': self.purchase_order.id,
            'unit_count': 2,
        })
        shipment.action_generate_units()
        first_unit, second_unit = shipment.unit_ids
        first_unit.customs_reference = 'CUSTOMS-TEST-1'
        second_unit.customs_reference = 'CUSTOMS-TEST-1'

        self.assertTrue(second_unit.duplicate_customs_reference)
        action = second_unit.action_view_duplicate_customs_reference()
        self.assertEqual(action['res_id'], first_unit.id)

    def test_arrival_creates_unit_linked_purchase_receipt(self):
        shipment = self.env['aqua.logistics.shipment'].create({
            'purchase_order_id': self.purchase_order.id,
            'unit_count': 1,
        })
        shipment.action_generate_units()
        unit = shipment.unit_ids
        unit.line_ids = [Command.create({
            'order_line_id': self.order_line.id,
            'quantity': 10,
        })]
        shipment.action_confirm()
        unit.tracking_number = 'AQUA-RECEIPT-1'
        for _stage in range(5):
            unit.action_advance_tracking()

        action = unit.action_create_receipt()
        self.assertEqual(action['res_model'], 'stock.picking')
        self.assertEqual(unit.receipt_picking_id.aqua_logistics_unit_id, unit)
        receipt_move = unit.receipt_picking_id.move_ids
        self.assertEqual(receipt_move.purchase_line_id, self.order_line)
        self.assertEqual(receipt_move.product_uom_qty, 10)
        self.assertTrue(all(
            picking.state == 'cancel'
            for picking in self.purchase_order.picking_ids
            if picking != unit.receipt_picking_id
        ))

    def test_vendor_bill_uses_received_quantity_and_requires_validated_receipt(self):
        shipment = self.env['aqua.logistics.shipment'].create({
            'purchase_order_id': self.purchase_order.id,
            'unit_count': 1,
        })
        shipment.action_generate_units()
        unit = shipment.unit_ids
        unit.line_ids = [Command.create({
            'order_line_id': self.order_line.id,
            'quantity': 10,
        })]
        shipment.action_confirm()
        unit.tracking_number = 'AQUA-BILL-1'
        for _stage in range(5):
            unit.action_advance_tracking()
        unit.action_create_receipt()

        with self.assertRaises(UserError):
            unit.action_create_vendor_bill()

        receipt = unit.receipt_picking_id
        receipt.move_ids.quantity = 10
        receipt.button_validate()
        self.assertEqual(receipt.state, 'done')

        action = unit.action_create_vendor_bill()
        self.assertEqual(action['res_model'], 'account.move')
        self.assertEqual(unit.vendor_bill_id.move_type, 'in_invoice')
        invoice_line = unit.vendor_bill_id.invoice_line_ids.filtered(
            lambda line: line.purchase_line_id == self.order_line,
        )
        self.assertEqual(len(invoice_line), 1)
        self.assertEqual(invoice_line.quantity, 10)
        self.assertEqual(unit.vendor_bill_id.amount_untaxed, 50)
        self.assertEqual(self.order_line.qty_received, 10)
        shipment = unit.shipment_id
        shipment.action_close_shipment()
        self.assertEqual(shipment.state, 'closed')
        self.assertTrue(shipment.closed_at)
        report_action = shipment.action_open_settlement_report()
        report = self.env['aqua.logistics.settlement.report'].browse(
            report_action['res_id'],
        )
        report_line = report.line_ids.filtered(
            lambda line: line.product_id == self.product,
        )
        self.assertEqual(report_line.quantity_received, 10)
        self.assertEqual(report_line.vendor_amount, 50)

    def test_sorting_uses_received_source_cost_and_supports_landed_costs(self):
        category = self.env['product.category'].create({
            'name': 'Aqua Logistics FIFO Test Category',
            'property_cost_method': 'fifo',
        })
        self.product.categ_id = category
        sorted_product = self.env['product.product'].create({
            'name': 'Aqua Logistics Sorted Product',
            'detailed_type': 'product',
            'categ_id': category.id,
            'uom_id': self.env.ref('uom.product_uom_unit').id,
            'uom_po_id': self.env.ref('uom.product_uom_unit').id,
        })

        shipment = self.env['aqua.logistics.shipment'].create({
            'purchase_order_id': self.purchase_order.id,
            'unit_count': 1,
        })
        shipment.action_generate_units()
        unit = shipment.unit_ids
        unit.line_ids = [Command.create({
            'order_line_id': self.order_line.id,
            'quantity': 10,
        })]
        shipment.action_confirm()
        unit.tracking_number = 'AQUA-SORT-1'
        for _stage in range(5):
            unit.action_advance_tracking()
        unit.action_create_receipt()
        unit.receipt_picking_id.move_ids.quantity = 10
        unit.receipt_picking_id.button_validate()
        unit.action_create_vendor_bill()

        sorting_action = unit.action_create_sorting()
        sorting = self.env['aqua.logistics.sorting'].browse(
            sorting_action['res_id'],
        )
        self.assertEqual(sorting.source_quantity, 10)
        sorting.line_ids = [Command.create({
            'product_id': sorted_product.id,
            'quantity': 5,
            'cost_share': 100,
        })]

        sorting.action_start_sorting()
        sorting.input_picking_id.move_ids.quantity = 10
        sorting.input_picking_id.button_validate()
        self.assertEqual(
            sum(sorting.input_picking_id.move_ids.stock_valuation_layer_ids.mapped('value')),
            -50,
        )

        sorting.action_create_sorted_receipt()
        sorting.output_picking_id.move_ids.quantity = 5
        sorting.output_picking_id.button_validate()
        self.assertEqual(
            sum(sorting.output_picking_id.move_ids.stock_valuation_layer_ids.mapped('value')),
            50,
        )
        sorting.action_finish_sorting()
        self.assertEqual(sorting.state, 'done')

        destination = self.env['stock.location'].create({
            'name': 'Aqua Logistics Sales Warehouse',
            'usage': 'internal',
            'location_id': sorting.output_picking_id.location_dest_id.id,
            'company_id': self.env.company.id,
        })
        sorting.sales_location_id = destination
        sorting.action_create_sales_transfer()
        self.assertEqual(
            sorting.sales_transfer_id.move_ids.product_id,
            sorted_product,
        )
        sorting.sales_transfer_id.button_validate()

        sorting.action_create_landed_cost()
        landed_cost = sorting.landed_cost_ids
        self.assertEqual(landed_cost.picking_ids, sorting.output_picking_id)
        service_product = self.env['product.product'].create({
            'name': 'Aqua Logistics Landed Cost',
            'detailed_type': 'service',
        })
        landed_cost.cost_lines = [Command.create({
            'product_id': service_product.id,
            'name': service_product.name,
            'price_unit': 10,
            'split_method': 'equal',
        })]
        landed_cost.compute_landed_cost()
        self.assertEqual(
            sum(landed_cost.valuation_adjustment_lines.mapped('additional_landed_cost')),
            10,
        )

    def test_sale_requires_transport_unit_with_available_quantity(self):
        shipment = self.env['aqua.logistics.shipment'].create({
            'purchase_order_id': self.purchase_order.id,
            'unit_count': 1,
        })
        shipment.action_generate_units()
        unit = shipment.unit_ids
        unit.line_ids = [Command.create({
            'order_line_id': self.order_line.id,
            'quantity': 10,
        })]
        shipment.action_confirm()
        unit.tracking_number = 'AQUA-SALE-1'
        for _stage in range(5):
            unit.action_advance_tracking()
        unit.action_create_receipt()
        unit.receipt_picking_id.move_ids.quantity = 10
        unit.receipt_picking_id.button_validate()

        customer = self.env['res.partner'].create({'name': 'Aqua Logistics Test Customer'})
        sale = self.env['sale.order'].create({
            'partner_id': customer.id,
            'order_line': [Command.create({
                'product_id': self.product.id,
                'product_uom_qty': 2,
            })],
        })
        with self.assertRaises(ValidationError):
            sale.action_confirm()

        sale.order_line.aqua_logistics_unit_id = unit
        sale.action_confirm()
        self.assertEqual(sale.state, 'sale')
        self.assertEqual(
            unit._get_available_quantity(self.product),
            8,
        )
        scrap = self.env['stock.scrap'].create({
            'product_id': self.product.id,
            'scrap_qty': 1,
            'aqua_logistics_unit_id': unit.id,
        })
        scrap.action_validate()
        self.assertEqual(scrap.state, 'done')
        self.assertEqual(unit._get_available_quantity(self.product), 7)
