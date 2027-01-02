def record(event, journal):
    journal.append(("audit", event["id"]))
