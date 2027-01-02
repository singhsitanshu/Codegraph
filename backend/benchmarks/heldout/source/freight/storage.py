def save(shipment, ledger, bin_name):
    ledger.append((shipment["id"], bin_name))
    return "stored"
