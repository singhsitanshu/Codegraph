from freight.routing import choose


def allocate(shipment, ledger):
    lane = "cold" if shipment["chilled"] else "regular"
    return choose(lane, shipment, ledger)
