"""Creates the teams and prints their new gateway keys once. Only a hash of each key is stored.

Run:  python -m gateway.seed
"""

from . import config
from .store import Store


def main() -> None:
    store = Store(config.DB_PATH)
    for name, budget, tiers in config.DEFAULT_TEAMS:
        key = store.add_team(name, budget, tiers)
        print(f"{name:<20} daily budget ${budget:<6} tiers {', '.join(tiers):<16} key {key}")
    print("\nKeys are shown only now. Set GATEWAY_KEY to one of them for the client.")


if __name__ == "__main__":
    main()
