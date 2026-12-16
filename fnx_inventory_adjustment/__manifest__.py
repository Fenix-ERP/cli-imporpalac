{
    "name": "Fénix Inventory Adjustment",
    "version": "17.0.2.0.0",
    "depends": ["stock_account", "web_notify", "mail"],
    "author": "FenixERP",
    "category": "Inventory",
    "license": "GPL-3",
    "website": "https://github.com/Fenix-ERP/l10n-ecuador",
    "data": [
        "data/sequence.xml",
        "security/ir.model.access.csv",
        "views/fnx_inventory_adjustment_views.xml",
        "views/fnx_adjustment_reason_views.xml",
        "views/fnx_inventory_adjustment_report_wizard_views.xml",
        "views/res_config_settings_views.xml",
    ],
    "external_dependencies": {
        "python": [
            "openpyxl",
        ],
    },
}
