#!/bin/sh
ulimit -c 0
exec /usr/bin/python3 -I -B -c '
import getpass,json,subprocess,sys,warnings,time
warnings.simplefilter("error", getpass.GetPassWarning)
if not sys.stdin.isatty():sys.exit("Private terminal required")
pin="7021e953abbe6e2b0e44e0ed062ad83df378708f4e3a6e9a767d6e63796f7e78"
command="cd /opt/mcore-live983/hybrid && echo "+pin+"  attach.py | sha256sum --status -c - && /usr/bin/python3 -IB attach.py"
def call(payload):
    ssh=["/usr/bin/ssh","-T","-o","StrictHostKeyChecking=yes","-o","ForwardAgent=no","-o","BatchMode=yes","-o","ConnectTimeout=10","mcore",command]
    r=subprocess.run(ssh,input=json.dumps(payload).encode()+b"\n",stdout=subprocess.PIPE,timeout=22)
    if r.returncode:sys.exit("Could not verify the locked connector.")
    return json.loads(r.stdout)
def show(d):
    print("Execution locked. Private connection",d.get("phase","unknown"))
    print("Last check",d.get("step","empty"))
    for name in ["contract","spot","isolated5","rates","flat","funded"]:
        if name in d:print(name,d[name])
print("M-CORE Live Hybrid | NO TRADING")
print("Read-only queries and private stream only. No account changes.")
print("Key stays in server RAM until Disconnect, service stop or reboot. No persistent storage.")
print("Use IP restrictions, disable transfers and withdrawals. Never share keys in chat.")
current=call(dict(action="status"))
show(current)
choice=input("1 Connect  |  2 Check  |  3 Disconnect  |  Enter to exit   ").strip()
if choice=="3":
    show(call(dict(action="drop")))
elif choice=="1":
    if current["phase"] not in ("empty","retry"):sys.exit("Disconnect the existing session first.")
    symbol=input("Market to check (default BTC-SWAP-USDT) ").strip().upper() or "BTC-SWAP-USDT"
    key=getpass.getpass("Toobit key (hidden) ")
    secret=getpass.getpass("Toobit secret (hidden) ")
    if not key or not secret:sys.exit("Cancelled")
    sent=call(dict(action="attach",key=key,secret=secret,symbol=symbol))
    del key,secret
    if not sent.get("accepted"):sys.exit("No change. Check existing session.")
    for i in range(7):
        time.sleep(2)
        d=call(dict(action="status"))
        if d["phase"] in ("online","retry","empty"):break
    show(d)
print("Trading remains locked.")
input("Enter to finish ")
'
