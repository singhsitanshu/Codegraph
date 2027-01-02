def record(event, journal):
    journal.append(("receipt", event["id"]))
    return event["id"]
