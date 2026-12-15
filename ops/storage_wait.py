"""Generate a patch only for the audited standalone maintenance tool."""
import hashlib
import sys
from pathlib import Path

def patch(source):
    old = b"uri=True, timeout=0)"
    if source.count(old) != 1:
        raise ValueError("unexpected sqlite connection")
    return source.replace(old,b"uri=True, timeout=2.0)")

if __name__ == "__main__":
    data = Path(sys.argv[1]).read_bytes()
    if hashlib.sha256(data).hexdigest() != "dd8f2bacdf95925c972c30597853c4817fd00abab7eac319931ffabb5510e029":
        raise SystemExit("unreviewed source")
    out = patch(data)
    compile(out, "storage.py", "exec")
    with Path(sys.argv[2]).open("xb") as f:
        f.write(out)
