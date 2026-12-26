#!/bin/sh
ulimit -c 0
exec /usr/bin/python3 -I -c '
import getpass,json,subprocess,sys,warnings
warnings.simplefilter("error", getpass.GetPassWarning)
if not sys.stdin.isatty():sys.exit("Private terminal required")
print("Read-only verification. Keep trading locked. Use an IP-restricted key with withdrawals and transfers disabled.")
save=input("Type SAVE to keep an encrypted server copy, or press Return for a one-time check: ")=="SAVE"
pair=[getpass.getpass("Toobit API key: "),getpass.getpass("Toobit secret: ")]
if not all(pair):sys.exit("Cancelled")
cmd="cd /opt/mcore-live983 && test -f /etc/mcore-live983/KILL && echo dbefd1723c87476c397530bf0502938a3612dc610fb199f9a3b7c92cc43b2077  provision.py | sha256sum --status -c - && python3 -IB provision.py"
sys.exit(subprocess.run(["/usr/bin/ssh","-T","-o","StrictHostKeyChecking=yes","-o","ForwardAgent=no","-o","BatchMode=yes","root@65.109.213.125",cmd],input=json.dumps([pair,save]).encode()+b"\n").returncode)
'
