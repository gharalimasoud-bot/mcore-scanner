#!/bin/sh
cd "$(dirname "$0")" || exit 1
ulimit -c 0
exec /usr/bin/python3 -I -c '
import getpass,json,subprocess,sys,warnings
warnings.simplefilter("error", getpass.GetPassWarning)
if not sys.stdin.isatty():
    sys.exit("Run from your private local Terminal")
print("Read-only Toobit balance verification via M-CORE SSH. No orders. No saved key.")
key=getpass.getpass("Toobit API key (hidden): ")
secret=getpass.getpass("API secret (hidden): ")
if not key or not secret: sys.exit("Cancelled")
subprocess.run(["/usr/bin/ssh","-T","-o","StrictHostKeyChecking=yes","-o","BatchMode=yes","-o","ForwardAgent=no","root@65.109.213.125","cd /opt/mcore-demo && echo c1d6c12dcc787a7cc5fd82967f305d0840a9b7330aada888cad91ca86043b93c  balance.py | sha256sum --status -c - && python3 -I balance.py"],input=json.dumps([key,secret]).encode()+b"\n",check=True)
'
