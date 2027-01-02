from freight.depots import cold as refrigerated
from freight.depots import regular


class DepotBusy(Exception):
    pass


LANES = {"cold": refrigerated, "regular": regular}


def choose(lane, shipment, ledger):
    if shipment["busy"]:
        raise DepotBusy(lane)
    return LANES[lane](shipment, ledger)
