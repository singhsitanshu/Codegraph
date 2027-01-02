"""Prepare deterministic source-only repositories for the two difficulty levels."""

from pathlib import Path


HERE = Path(__file__).resolve().parent
VARIANTS = ("control", "hard")
DECOY_MODULES = 32
DECOY_TYPES = ("Ledger", "Inspection", "Inventory", "Packaging", "Fulfillment")


def _replace(path: Path, old: str, new: str, count: int = 1) -> None:
    source = path.read_text()
    if source.count(old) != count:
        raise ValueError(f"The control transformation no longer matches {path.name}")
    path.write_text(source.replace(old, new), encoding="utf-8")


def prepare(root: Path) -> None:
    root.mkdir()
    for variant in VARIANTS:
        repo = root / variant
        freight = repo / "freight"
        freight.mkdir(parents=True)
        for path in sorted((HERE / "source" / "freight").glob("*.py")):
            (freight / path.name).write_bytes(path.read_bytes())

        # Unrelated but legal implementations with the same bare name. They
        # stay byte-identical in the control so only the target name changes.
        addons = repo / "addons"
        addons.mkdir()
        for index in range(DECOY_MODULES):
            text = "\n\n\n".join(
                f"class {name}:\n"
                "    def record(self, event, journal):\n"
                f'        journal.append(("{name.lower()}-{index:02d}", event["id"]))\n\n'
                "    def complete(self, event, journal):\n"
                "        return self.record(event, journal)"
                for name in DECOY_TYPES
            )
            (addons / f"station_{index:02d}.py").write_text(text + "\n", encoding="utf-8")

        if variant == "control":
            _replace(freight / "receipt.py", "record", "record_dispatch_receipt")
            _replace(
                freight / "intake.py",
                "from freight.receipt import record",
                "from freight.receipt import record_dispatch_receipt",
            )
            _replace(freight / "intake.py", "return record(", "return record_dispatch_receipt(")
            _replace(
                freight / "replay.py",
                "from freight.receipt import record as restore_receipt",
                "from freight.receipt import record_dispatch_receipt",
            )
            _replace(freight / "replay.py", "restore_receipt(", "record_dispatch_receipt(")
            _replace(
                freight / "manifest.py",
                "    callback = seal_manifest\n    queue.submit(\n        callback,",
                "    queue.submit(\n        seal_manifest,",
            )
            _replace(
                freight / "routing.py",
                "from freight.depots import cold as refrigerated\nfrom freight.depots import regular",
                "from freight.depots import cold, regular",
            )
            _replace(freight / "routing.py", 'LANES = {"cold": refrigerated, "regular": regular}\n\n\n', "")
            _replace(
                freight / "routing.py",
                "    return LANES[lane](shipment, ledger)",
                '    if lane == "cold":\n        return cold(shipment, ledger)\n'
                "    return regular(shipment, ledger)",
            )
