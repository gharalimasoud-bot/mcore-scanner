import subprocess
import sys
import tempfile

# Run only explicitly supplied safe commands. Full failure output is never filtered.
with tempfile.TemporaryFile() as output:
    result = subprocess.run(sys.argv[1:], stdout=output, stderr=subprocess.STDOUT)
    output.seek(0)
    if result.returncode:
        while chunk := output.read(65536):
            sys.stdout.buffer.write(chunk)
    else:
        size = output.seek(0, 2)
        print(f"PASS: command completed; {size} output bytes suppressed")
raise SystemExit(result.returncode if result.returncode >= 0 else 128 - result.returncode)
