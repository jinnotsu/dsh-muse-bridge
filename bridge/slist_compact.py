import gw, json
g = gw.Gateway()
v = g.call("session/list", {"_request": {}})
items = v["items"]
print("sessions:", len(items))
for s in items:
    print(s["sessionId"][:13], "| running:", s.get("running"), "| cwd:", s.get("cwd"))
