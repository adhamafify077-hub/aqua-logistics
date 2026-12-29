def migrate(cr, version):
    """Keep the typed amounts aside: the total of charges is now computed."""
    cr.execute("ALTER TABLE aqua_container RENAME COLUMN charges TO charges_before")
