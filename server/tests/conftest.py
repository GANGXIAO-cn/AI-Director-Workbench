import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))


import pytest


@pytest.fixture
def legacy_text_snapshot(monkeypatch):
    """Replay the actual pre-upgrade manifest shape, with no grant of a second correction."""
    from workbench.storage import Store
    freeze = Store.freeze

    def old_snapshot(store, run_id, header, inputs):
        frozen = {key: value for key, value in header.items() if key != "correctionLimit"}
        return freeze(store, run_id, frozen, inputs)

    monkeypatch.setattr(Store, "freeze", old_snapshot)
