Aqua Logistics
==============

This addon starts the shipment workflow from a confirmed purchase order.
It supports sea, land, and air shipment types, creates uniquely numbered
transport units, allocates purchase quantities to each unit, and tracks
each unit through its mode-specific arrival stages.

Workflow
--------

1. Select the shipping method and expected arrival on a purchase order.
2. Confirm the purchase order and use **Create Shipment**.
3. Set the number of containers, trucks, or airway bills and generate them.
4. Allocate every purchase order line across the generated units. The shipment
   cannot start until each ordered quantity is allocated exactly.
5. Add each unit's tracking number, start tracking, and advance its status.
   The shipment changes to **Arrived** once all its units reach their final
   stage.
6. Create the unit's warehouse receipt and validate it in Inventory.
7. Create a vendor bill from the quantities actually received on that unit.
   The standard Odoo payment status is shown on the transport unit.

Sorting and landed costs are also implemented as standard stock transfers.
A source product is consumed into a sorting location, sorted products are
received back into the warehouse, and Odoo landed costs can be applied to
the sorted-product receipt.

Sales lines can select the logistics transport unit. Confirmation is blocked
when a storable product line has no unit or exceeds that unit's available
quantity. Shipment payment status is derived only from unit vendor bills;
expense bills are not included.

The shipment can be closed after all units have arrived, their receipts are
validated, vendor bills exist, and any sorting orders are completed. Unit
records retain linked sale lines and stage timing history. Tracking views
include late-arrival filters, kanban/calendar display, stage-duration reports,
customs-reference duplicate warnings, and port/yard charge summaries.
Closed shipments provide a settlement report with received, sorted, damaged,
sold and remaining quantities, supplier-bill amount, sales amount, landed
cost, allocated port charges, expenses, and net amount by transport unit and
product.

Sorting orders can create an internal transfer to a selected sales location.
Transport units also expose standard Odoo scrap orders for damage write-offs;
the logistics link checks that write-off quantities do not exceed the unit's
remaining received or sorted stock.
