"""Load the external plugin with the same package semantics as Hermes discovery."""
import importlib.util
import sys
from pathlib import Path

plugin = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("proactive_agent", plugin / "__init__.py")
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
