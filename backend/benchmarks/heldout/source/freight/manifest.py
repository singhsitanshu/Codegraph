from freight.archive import seal_manifest


def schedule(shipment, queue, archive):
    if shipment["dry_run"]:
        return {"would_seal": shipment["id"]}
    callback = seal_manifest
    queue.submit(
        callback,
        shipment,
        archive,
    )
    return {"queued": shipment["id"]}
