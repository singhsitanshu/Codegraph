from freight.storage import save


def cold(shipment, ledger):
    return save(shipment, ledger, "ice")


def regular(shipment, ledger):
    return save(shipment, ledger, "ambient")
