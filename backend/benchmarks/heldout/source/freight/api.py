from freight.service import stage


def post(shipment, ledger):
    if not shipment.get("id"):
        return "rejected"
    return stage(shipment, ledger)
