"""Compare an image's `pip list --format=freeze` with uv.lock and pyproject.toml.

Usage (from the repo root):  python scripts/verify/depdiff.py <freeze-file>
Prints the direct-dependency table and the transitive packages whose major differs.
Exit 1 if a DIRECT runtime dependency's major differs from uv.lock, or if the image
holds a package the lock does not know (pip itself excepted). Transitive majors are
reported, not failed.
"""

import re
import sys
import tomllib

if len(sys.argv) != 2:
    sys.exit("usage: depdiff.py <pip-freeze-file>")


def norm(n: str) -> str:
    return re.sub(r"[-_.]+", "-", n).lower()


def major(v: str) -> str:
    return v.split(".")[0]


img = {}
for line in open(sys.argv[1]):
    if "==" in line:
        n, v = line.strip().split("==", 1)
        img[norm(n)] = v
lock = {norm(p["name"]): p["version"] for p in tomllib.load(open("uv.lock", "rb"))["package"]}
deps = tomllib.load(open("pyproject.toml", "rb"))["project"]["dependencies"]

bad = False
direct = []
print(f"{'package':24}{'uv.lock':12}{'fresh (image)':16}{'major bump'}")
for d in deps:
    name = re.split(r"[\[<>=!~ ]", d, maxsplit=1)[0]
    n = norm(name)
    direct.append(n)
    lv, fv = lock.get(n, "?"), img.get(n, "?")
    bump = major(lv) != major(fv)
    bad |= bump
    print(f"{name:24}{lv:12}{fv:16}{'YES' if bump else '-'}")
print("\ntransitive packages whose major differs (lock -> fresh):")
for n in sorted(img):
    if n in direct or n not in lock:
        continue
    if major(lock[n]) != major(img[n]):
        print(f"  {n}: {lock[n]} -> {img[n]}")
extra = sorted(set(img) - set(lock) - {"pip"})
print("\nin image, not in lock:", extra)
sys.exit(1 if bad or extra else 0)
