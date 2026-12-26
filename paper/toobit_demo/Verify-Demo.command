#!/bin/sh
cd "$(dirname "$0")" || exit 1
ulimit -c 0
exec /usr/bin/python3 -I -c '
import getpass,json,subprocess,sys,warnings
warnings.simplefilter("error", getpass.GetPassWarning)
if not sys.stdin.isatty():
    sys.exit("Run from your private local Terminal")
print("Toobit V1/V2 via SSH: futures balances, contract permission, recent futures asset labels only. No orders. No saved key.")
key=getpass.getpass("Toobit API key (hidden): ")
secret=getpass.getpass("API secret (hidden): ")
if not key or not secret: sys.exit("Cancelled")
subprocess.run(["/usr/bin/ssh","-T","-o","StrictHostKeyChecking=yes","-o","BatchMode=yes","-o","ForwardAgent=no","root@65.109.213.125","cd /opt/mcore-demo && echo f8ccd3bd4d4b717340b372111143c7601645bc0612c18d6104aaf8f10e911468  inspect_demo.py | sha256sum --status -c - && python3 -IB inspect_demo.py"],input=json.dumps([key,secret]).encode()+b"\n",check=True)
'
