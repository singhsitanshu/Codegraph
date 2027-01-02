from freight.receipt import record as restore_receipt


def repair(events, journal):
    return [restore_receipt(event, journal) for event in events if event["missing"]]
