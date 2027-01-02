from freight.policy import allocate
from freight.routing import DepotBusy


def stage(shipment, ledger):
    try:
        return allocate(shipment, ledger)
    except DepotBusy:
        return "retry"
