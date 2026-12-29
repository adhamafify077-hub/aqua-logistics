from odoo import fields, models
from odoo.tools import SQL

from ..models.aqua_container import STAGES
from ..models.purchase_order import TRANSPORT_TYPES


class AquaContainerReport(models.Model):
    """One row per container and product: received, damaged, sold, remaining, sales and expenses."""
    _name = 'aqua.container.report'
    _description = 'Container Statement'
    _auto = False
    _order = 'container_id, product_id'
    _rec_name = 'product_id'

    container_id = fields.Many2one('aqua.container', 'Code', readonly=True)
    shipment_id = fields.Many2one('aqua.shipment', 'Shipment Order', readonly=True)
    company_id = fields.Many2one('res.company', readonly=True)
    currency_id = fields.Many2one('res.currency', readonly=True)
    partner_id = fields.Many2one('res.partner', 'Supplier', readonly=True)
    consignment_no = fields.Char('Consignment No.', readonly=True)
    unit_no = fields.Char('Container Number', readonly=True)
    product_id = fields.Many2one('product.product', 'Product', readonly=True)
    received_qty = fields.Float('Received Quantity', readonly=True, digits='Product Unit')
    sorted_qty = fields.Float('Sorted Quantity', readonly=True, digits='Product Unit')
    scrapped_qty = fields.Float('Damaged Quantity', readonly=True, digits='Product Unit')
    sold_qty = fields.Float('Sold Quantity', readonly=True, digits='Product Unit')
    remaining_qty = fields.Float('Remaining Quantity', readonly=True, digits='Product Unit')
    price_unit = fields.Monetary('Selling Price', readonly=True, aggregator=None)
    amount_sold = fields.Monetary('Total Amount', readonly=True)
    expenses = fields.Monetary('Expenses', readonly=True)
    amount_net = fields.Monetary('Net Amount', readonly=True)
    location_id = fields.Many2one('stock.location', 'Stock Location', readonly=True)

    @property
    def _table_sql(self) -> SQL:
        for model in ('stock.move.line', 'stock.move', 'stock.quant', 'stock.lot', 'sale.order.line', 'sale.order',
                      'aqua.container', 'stock.valuation.adjustment.lines', 'stock.landed.cost'):
            self.env[model].flush_model()
        return SQL("""(
            WITH moves AS (
                SELECT COALESCE(lot.aqua_container_id, move.aqua_container_id) AS container_id,
                       line.product_id,
                       BOOL_AND(line.lot_id IS NULL) AS untracked,
                       SUM(line.quantity_product_uom * CASE
                           WHEN source.usage = 'supplier' THEN 1 WHEN dest.usage = 'supplier' THEN -1 ELSE 0 END
                       ) AS receipts,
                       SUM(line.quantity_product_uom * CASE
                           WHEN COALESCE(move.raw_material_production_id, origin.raw_material_production_id) IS NULL THEN 0
                           WHEN dest.usage = 'production' THEN 1 WHEN source.usage = 'production' THEN -1 ELSE 0 END) AS consumed,
                       SUM(line.quantity_product_uom * CASE
                           WHEN COALESCE(move.production_id, origin.production_id) IS NULL THEN 0
                           WHEN source.usage = 'production' THEN 1 WHEN dest.usage = 'production' THEN -1 ELSE 0 END) AS sorted,
                       SUM(CASE WHEN move.is_scrap THEN line.quantity_product_uom ELSE 0 END) AS scrapped,
                       SUM(line.quantity_product_uom * CASE
                           WHEN dest.usage = 'customer' THEN 1 WHEN source.usage = 'customer' THEN -1 ELSE 0 END
                       ) AS sold,
                       MAX(line.id) FILTER (WHERE dest.usage = 'internal') AS last_line_id
                  FROM stock_move_line line
                  JOIN stock_move move ON move.id = line.move_id
             LEFT JOIN stock_move origin ON origin.id = move.origin_returned_move_id
             LEFT JOIN stock_lot lot ON lot.id = line.lot_id
                  JOIN stock_location source ON source.id = line.location_id
                  JOIN stock_location dest ON dest.id = line.location_dest_id
                 WHERE move.state = 'done' AND COALESCE(lot.aqua_container_id, move.aqua_container_id) IS NOT NULL
              GROUP BY COALESCE(lot.aqua_container_id, move.aqua_container_id), line.product_id
            ), quants AS (
                SELECT lot.aqua_container_id AS container_id, quant.product_id, SUM(quant.quantity) AS remaining
                  FROM stock_quant quant
                  JOIN stock_lot lot ON lot.id = quant.lot_id
                  JOIN stock_location location ON location.id = quant.location_id
                 WHERE location.usage IN ('internal', 'transit') AND lot.aqua_container_id IS NOT NULL
              GROUP BY lot.aqua_container_id, quant.product_id
            ), sales AS (
                SELECT line.aqua_container_id AS container_id, line.product_id,
                       SUM(line.price_subtotal / NULLIF(line.product_uom_qty, 0) * line.qty_delivered
                           / COALESCE(NULLIF(sale.currency_rate, 0), 1)) AS amount
                  FROM sale_order_line line
                  JOIN sale_order sale ON sale.id = line.order_id
                 WHERE sale.state = 'sale' AND line.aqua_container_id IS NOT NULL
              GROUP BY line.aqua_container_id, line.product_id
            ), costs AS (
                SELECT move.aqua_container_id AS container_id, adjustment.product_id,
                       SUM(adjustment.additional_landed_cost) AS amount
                  FROM stock_valuation_adjustment_lines adjustment
                  JOIN stock_landed_cost cost ON cost.id = adjustment.cost_id
                  JOIN stock_move move ON move.id = adjustment.move_id
                 WHERE cost.state = 'done' AND move.aqua_container_id IS NOT NULL
              GROUP BY move.aqua_container_id, adjustment.product_id
            )
            SELECT moves.last_line_id AS id,
                   moves.container_id,
                   container.shipment_id,
                   container.company_id,
                   company.currency_id,
                   container.partner_id,
                   container.consignment_no,
                   container.unit_no,
                   moves.product_id,
                   moves.receipts - moves.consumed + moves.sorted AS received_qty,
                   moves.sorted AS sorted_qty,
                   moves.scrapped AS scrapped_qty,
                   moves.sold AS sold_qty,
                   -- The shipment product is a consumable: what is left of it comes from its moves.
                   CASE WHEN moves.untracked THEN moves.receipts - moves.consumed - moves.sold - moves.scrapped
                        ELSE COALESCE(quants.remaining, 0) END AS remaining_qty,
                   COALESCE(sales.amount, 0) / NULLIF(moves.sold, 0) AS price_unit,
                   COALESCE(sales.amount, 0) AS amount_sold,
                   COALESCE(costs.amount, 0) AS expenses,
                   COALESCE(sales.amount, 0) - COALESCE(costs.amount, 0) AS amount_net,
                   last_line.location_dest_id AS location_id
              FROM moves
              JOIN aqua_container container ON container.id = moves.container_id
              JOIN res_company company ON company.id = container.company_id
              JOIN stock_move_line last_line ON last_line.id = moves.last_line_id
         LEFT JOIN quants ON quants.container_id = moves.container_id AND quants.product_id = moves.product_id
         LEFT JOIN sales ON sales.container_id = moves.container_id AND sales.product_id = moves.product_id
         LEFT JOIN costs ON costs.container_id = moves.container_id AND costs.product_id = moves.product_id
             WHERE ROUND((moves.receipts - moves.consumed + moves.sorted)::numeric, 5) <> 0
                OR COALESCE(costs.amount, 0) <> 0
        )""")


class AquaPartyReport(models.Model):
    """One row per tracked container, to count arrivals and delays by any party."""
    _name = 'aqua.party.report'
    _description = 'Shipments by Party'
    _auto = False
    _order = 'id'
    _rec_name = 'container_id'

    container_id = fields.Many2one('aqua.container', 'Code', readonly=True)
    company_id = fields.Many2one('res.company', readonly=True)
    transport_type = fields.Selection(TRANSPORT_TYPES, readonly=True)
    partner_id = fields.Many2one('res.partner', 'Supplier', readonly=True)
    shipping_line_id = fields.Many2one('res.partner', 'Shipping Line', readonly=True)
    airline_id = fields.Many2one('res.partner', 'Airline', readonly=True)
    broker_id = fields.Many2one('res.partner', 'Customs Broker', readonly=True)
    border_id = fields.Many2one('aqua.border', 'Border', readonly=True)
    eta = fields.Date('Expected Arrival', readonly=True)
    total = fields.Integer('Number of Shipments', readonly=True)
    arrived = fields.Integer('Arrived', readonly=True)
    not_arrived = fields.Integer('Not Arrived', readonly=True)
    late = fields.Integer('Past Due', readonly=True)
    delay_days = fields.Float('Average Days After Due Date', readonly=True, aggregator='avg', digits=(16, 1))

    @property
    def _table_sql(self) -> SQL:
        self.env['aqua.container'].flush_model()
        return SQL("""(
            SELECT id, id AS container_id, company_id, transport_type, partner_id, shipping_line_id, airline_id,
                   broker_id, border_id, eta, 1 AS total,
                   CASE WHEN is_arrived THEN 1 ELSE 0 END AS arrived,
                   CASE WHEN is_arrived THEN 0 ELSE 1 END AS not_arrived,
                   CASE WHEN NOT is_arrived AND eta < %s THEN 1 ELSE 0 END AS late,
                   CASE WHEN is_arrived THEN arrival_date - eta END AS delay_days
              FROM aqua_container
             WHERE is_tracked
        )""", fields.Date.context_today(self))


class AquaStageReport(models.Model):
    """Days spent in every stage that was left, with the total of the whole trip."""
    _name = 'aqua.stage.report'
    _description = 'Stage Duration'
    _auto = False
    _order = 'transport_type, stage, id'
    _rec_name = 'container_id'

    container_id = fields.Many2one('aqua.container', 'Code', readonly=True)
    company_id = fields.Many2one('res.company', readonly=True)
    partner_id = fields.Many2one('res.partner', 'Supplier', readonly=True)
    transport_type = fields.Selection(TRANSPORT_TYPES, readonly=True)
    stage = fields.Selection(STAGES, readonly=True)
    is_arrived = fields.Boolean('Arrived', readonly=True)
    date_start = fields.Datetime('Entered On', readonly=True)
    date_end = fields.Datetime('Left On', readonly=True)
    days = fields.Float('Average Days', readonly=True, aggregator='avg', digits=(16, 1))
    trip_days = fields.Float(
        'Average Total Until Arrival', readonly=True, aggregator='avg', digits=(16, 1),
        help='From the creation of the shipment order until the arrival.')

    @property
    def _table_sql(self) -> SQL:
        self.env['aqua.stage.log'].flush_model()
        self.env['aqua.container'].flush_model()
        return SQL("""(
            SELECT log.id, log.container_id, container.company_id, container.partner_id, log.transport_type,
                   log.stage, container.is_arrived, log.date_start, log.date_end, log.days,
                   CASE WHEN container.is_arrived
                        THEN SUM(log.days) OVER (PARTITION BY log.container_id) END AS trip_days
              FROM aqua_stage_log log
              JOIN aqua_container container ON container.id = log.container_id
             WHERE log.date_end IS NOT NULL
        )""")