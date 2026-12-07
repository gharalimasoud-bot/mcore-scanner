import ast
import json
import subprocess
from pathlib import Path

root = Path(__file__).resolve().parents[2]
manifest = json.loads((root / "tools/dev/manifest.json").read_text())
for name in manifest["protected_files"]:
    expected = subprocess.check_output(["git", "show", manifest["baseline"] + ":" + name], cwd=root)
    if (root / name).read_bytes() != expected:
        raise SystemExit("Protected file differs: " + name)
for path in root.glob("*.py"):
    ast.parse(path.read_text())
print("PASS: baseline files identical and application syntax valid")
