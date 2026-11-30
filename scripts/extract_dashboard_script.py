#!/usr/bin/env python3
"""Extract inline dashboard script for node --check."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
html = (ROOT / "src/rhexas/worker/static/index.html").read_text(encoding="utf-8")
start = html.index("<script>") + len("<script>")
end = html.index("</script>", start)
out = ROOT / "scripts" / ".dashboard-script-check.js"
out.write_text(html[start:end], encoding="utf-8")
print(out)