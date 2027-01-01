from physiosync.adapters.bitalino import BitalinoAdapter
from physiosync.adapters.replay import ReplayAdapter

# Adapter id -> factory. The session manager builds adapters from here.
ADAPTERS = {
    "bitalino": BitalinoAdapter,
    "replay:bitalino": lambda: ReplayAdapter("bitalino"),
    "replay:tobii": lambda: ReplayAdapter("tobii"),
}
