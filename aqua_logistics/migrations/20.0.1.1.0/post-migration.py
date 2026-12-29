import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """The shipment products were tracked by lot: turn them into consumables. The sorted products keep their lots."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    products = env['aqua.shipment.line'].search([]).product_id | env['purchase.order.line'].search([
        ('order_id.aqua_purchase_type', '=', 'import'), ('order_id.state', '=', 'purchase')]).product_id
    sorted_products = env['mrp.production'].search([('aqua_container_id', '!=', False)]).move_byproduct_ids.product_id
    tracked = products.filtered(lambda p: p.type == 'consu' and p.is_storable)
    for product in tracked & sorted_products:
        _logger.warning("%s is both bought on shipments and sorted: left unchanged.", product.display_name)
    tracked -= sorted_products
    if tracked:
        env.flush_all()
        ids = tuple(tracked.ids)
        templates = tuple(tracked.product_tmpl_id.ids)
        # From now on the move, and not its lot, tells the container.
        cr.execute("""
            UPDATE stock_move move SET aqua_container_id = lot.aqua_container_id
              FROM stock_move_line line JOIN stock_lot lot ON lot.id = line.lot_id
             WHERE line.move_id = move.id AND move.aqua_container_id IS NULL
               AND lot.aqua_container_id IS NOT NULL AND move.product_id IN %s""", [ids])
        cr.execute("UPDATE stock_move_line SET lot_id = NULL, lot_name = NULL WHERE product_id IN %s", [ids])
        for model in ('mrp.production', 'mrp.unbuild'):
            for field in env[model]._fields.values():
                if field.type == 'many2many' and field.store and field.comodel_name == 'stock.lot':
                    cr.execute(
                        f'DELETE FROM "{field.relation}" WHERE "{field.column2}" IN '  # noqa: S608
                        '(SELECT id FROM stock_lot WHERE product_id IN %s)', [ids])
        cr.execute("DELETE FROM stock_quant WHERE product_id IN %s", [ids])
        cr.execute("DELETE FROM product_value WHERE product_id IN %s AND lot_id IS NOT NULL", [ids])
        cr.execute("DELETE FROM stock_lot WHERE product_id IN %s", [ids])
        cr.execute(
            "UPDATE product_template SET is_storable = FALSE, tracking = NULL, lot_valuated = FALSE WHERE id IN %s",
            [templates])
        env.invalidate_all()
        for company in env['purchase.order'].search([('aqua_purchase_type', '=', 'import')]).company_id:
            tracked._aqua_prepare_for_shipment(company)
        _logger.info("Shipment products turned into consumables: %s", ', '.join(tracked.mapped('display_name')))
    env['aqua.container'].search([('is_tracked', '=', True)])._refresh_quantities()