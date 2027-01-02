from freight import audit
from freight.receipt import record


def accept(event, journal):
    audit.record(event, journal)
    if event["draft"]:
        return None
    return record(event, journal)
