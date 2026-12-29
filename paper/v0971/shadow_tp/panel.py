from pathlib import Path
import sys
p=Path(sys.argv[1])
s=p.read_text()
anchor='<section id="tp1Net20"'
assert s.count(anchor)==1
if 'id="forwardTP"' not in s:
    p.write_text(s.replace(anchor,Path(__file__).with_name('panel.html').read_text()+anchor))
