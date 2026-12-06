import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "load_test", Path(__file__).parent.parent / "scripts" / "load_test.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_percentile_math():
    values = list(range(1, 101))
    assert module.percentile(values, 50) == 50
    assert module.percentile(values, 95) == 95
    assert module.percentile(values, 99) == 99
    assert module.percentile([], 95) == 0.0
