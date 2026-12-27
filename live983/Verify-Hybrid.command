#!/bin/sh
ulimit -c 0
exec /usr/bin/python3 -I -B -c '
import getpass,json,subprocess,sys,warnings
warnings.simplefilter("error", getpass.GetPassWarning)
if not sys.stdin.isatty():sys.exit("Private terminal required")
print("Read-only Toobit Futures check via the configured mcore SSH host. No saving or trading.")
symbol=input("Market (default BTC-SWAP-USDT): ").strip().upper() or "BTC-SWAP-USDT"
key=getpass.getpass("Toobit key (hidden): ")
secret=getpass.getpass("Toobit secret (hidden): ")
if not key or not secret:sys.exit("Cancelled")
cmd="cd /opt/mcore-live983/hybrid && test -f /etc/mcore-live983/KILL && echo 78d5530f53a2970307eb8bd9006832d6308316c5c803429dbe26ab57220ad926  account.py | sha256sum --status -c - && python3 -IB account.py"
sys.exit(subprocess.run(["/usr/bin/ssh","-T","-o","StrictHostKeyChecking=yes","-o","ForwardAgent=no","-o","BatchMode=yes","-o","ConnectTimeout=10","mcore",cmd],input=json.dumps([key,secret,symbol]).encode()+b"\n").returncode)
'
