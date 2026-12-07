import runpy
from pathlib import Path
# No downloads, shell hooks, global configuration or persistent processes.
runpy.run_path(str(Path(__file__).with_name("verify.py")), run_name="__main__")
print("Repository tooling ready; no installation state created")
