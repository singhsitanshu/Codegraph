def seal_manifest(shipment, archive):
    archive.append(("sealed", shipment["id"]))
