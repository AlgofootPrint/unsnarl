"""Split the Arm serial log into evidence files: =====BEGIN ev/<name> ... =====END ev/<name>."""
import os, sys

log, out = sys.argv[1], sys.argv[2]
os.makedirs(out, exist_ok=True)
cur, buf, info, in_info = None, [], [], False
for raw in open(log, "rb"):
    line = raw.decode("utf-8", "replace").rstrip("\r\n").rstrip("\r")
    if line.startswith("=====INFO"):
        in_info = True
        continue
    if line.startswith("=====BEGIN "):
        in_info = False
        cur, buf = os.path.basename(line.split(" ", 1)[1].strip()), []
        continue
    if line.startswith("=====END ") and cur:
        with open(os.path.join(out, cur), "w", newline="\n") as f:
            f.write("\n".join(buf) + ("\n" if buf else ""))
        print("wrote %-22s %7d lines" % (cur, len(buf)))
        cur = None
        continue
    if cur is not None:
        buf.append(line)
    elif in_info and not line.startswith("--->"):
        info.append(line)
    elif line.startswith("--->"):
        in_info = False
with open(os.path.join(out, "target-info.txt"), "w", newline="\n") as f:
    f.write("\n".join(info[:12]) + "\n")
