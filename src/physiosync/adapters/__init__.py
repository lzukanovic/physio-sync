from physiosync.adapters.bitalino import BitalinoAdapter
from physiosync.adapters.replay import ReplayAdapter
from physiosync.adapters.tobii import TobiiAdapter

# Adapter id -> factory. The session manager builds adapters from here.
ADAPTERS = {
    "bitalino": BitalinoAdapter,
    "tobii": TobiiAdapter,
    "replay:bitalino": lambda: ReplayAdapter("bitalino"),
    "replay:tobii": lambda: ReplayAdapter("tobii"),
}
