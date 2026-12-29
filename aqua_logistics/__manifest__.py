{
    'name': 'Aqua Logistics',
    'version': '20.0.1.1.7',
    'category': 'Supply Chain/Shipments',
    'sequence': 12,
    'summary': 'Shipments by sea, land and air: tracking, receipt, sorting, landed costs and sales per container',
    'description': """
Aqua Logistics
==============
* Shipment orders created from the purchase order (sea, land, air)
* One tracking record per container, truck or air waybill, with its own stages
* Receipt, vendor bill, sorting, expenses and landed costs per container
* Sales, statements and closing per container
""",
    'depends': [
        'purchase_stock',
        'sale_management',
        'sale_stock',
        'mrp_account',
        'mrp_landed_costs',
        'accountant',
        'analytic',
    ],
    'data': [
        'security/aqua_security.xml',
        'data/aqua_data.xml',
        'wizard/aqua_notice_views.xml',
        'report/aqua_reports_templates.xml',
        'report/aqua_reports_views.xml',
        'views/aqua_container_views.xml',
        'views/aqua_shipment_views.xml',
        'views/mrp_production_views.xml',
        'views/aqua_transfer_views.xml',
        'views/aqua_border_views.xml',
        'views/purchase_views.xml',
        'views/stock_views.xml',
        'views/account_views.xml',
        'views/sale_views.xml',
        'views/aqua_menus.xml',
        'security/ir.access.csv',
    ],
    'assets': {
        'web.assets_backend': [
            'aqua_logistics/static/src/**/*',
        ],
    },
    'application': True,
    'installable': True,
    'author': 'Masa Technology',
    'license': 'LGPL-3',
}