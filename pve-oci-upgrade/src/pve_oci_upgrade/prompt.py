"""Interactive choices for settings that were not given."""


def choose_storage(storages: list[dict], purpose: str, option: str) -> str:
    """Return the only storage in the list, or ask the user to pick one.

    `purpose` completes "Available storages for ..."; `option` is the CLI flag
    that answers the question up front.
    """
    if not storages:
        raise RuntimeError(f"No storage on this node supports {purpose}.")
    if len(storages) == 1:
        name = storages[0]["storage"]
        print(f"  Auto-selected storage for {purpose}: {name}")
        return name

    print(f"\n  Available storages for {purpose}:")
    for i, s in enumerate(storages, 1):
        avail_gb, total_gb = s["avail"] / (1024**3), s["total"] / (1024**3)
        print(f"    {i}) {s['storage']}  ({s['type']}, {avail_gb:.1f} GB free / {total_gb:.1f} GB total)")
    while True:
        try:
            choice = int(input(f"\n  Select storage [1-{len(storages)}]: "))
        except EOFError:
            # No terminal, e.g. a CI job: asking again would loop forever.
            raise RuntimeError(
                f"Several storages support {purpose} and there is no terminal to ask on. "
                f"Choose one with {option} or in the YAML file.") from None
        except ValueError:
            choice = 0
        if 1 <= choice <= len(storages):
            return storages[choice - 1]["storage"]
        print("  Invalid choice, try again.")
