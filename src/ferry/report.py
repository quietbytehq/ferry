"""Run reports people can keep: one self-contained HTML page per fix (or dry run, or queue of fixes).

Built only from the run's own record (the Optimize log). Nothing here talks to a server. Every value is escaped:
VM names, notes and guest output are text from other systems.
"""

from __future__ import annotations

import re
from html import escape as esc

from . import __version__
from .legal import DISCLAIMER

VOLATILE = ("digest", "lock", "meta", "vmgenid")
SECRET = re.compile(r"(password|passwd|secret|token|cipassword)", re.I)     # never printed, whatever they hold

CSS = """
body{font:15px/1.5 -apple-system,Segoe UI,Roboto,Ubuntu,sans-serif;color:#1B2733;background:#F3F6F9;margin:0;padding:28px}
.page{max-width:920px;margin:0 auto}
h1{font-size:24px;color:#0B2E4A;margin:0 0 2px}
h2{font-size:16px;color:#0B2E4A;margin:26px 0 8px}
.sub{color:#6B7A89;margin:0 0 18px}
.card{background:#fff;border:1px solid #E3E8EF;border-radius:10px;padding:16px 20px;margin:12px 0}
.res{border-radius:10px;padding:12px 16px;margin:14px 0;font-weight:600}
.ok{background:#E3F5EC;color:#157A52}.warn{background:#FFF3DC;color:#9A6200}.fail{background:#FCE8E8;color:#B53333}
.info{background:#E6F0FB;color:#1F5FA8}
table{border-collapse:collapse;width:100%}
td,th{text-align:left;vertical-align:top;padding:6px 10px 6px 0;border-bottom:1px solid #EEF2F6}
th{font-size:11px;letter-spacing:.6px;text-transform:uppercase;color:#6B7A89;font-weight:700}
td.k{white-space:nowrap;font-weight:600;width:1%}
code,.mono{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:13px;word-break:break-all}
.old{color:#6B7A89}.muted{color:#6B7A89}
ol{margin:4px 0 0 20px;padding:0}
.log{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12.5px;white-space:pre-wrap;margin:0}
.foot{color:#6B7A89;font-size:12.5px;margin-top:26px}
@media print{body{background:#fff;padding:0}.card{break-inside:avoid}}
"""


def _val(key: str, v) -> str:
    return "(hidden)" if SECRET.search(str(key)) else str(v)


def config_changes(before: dict, after: dict) -> list[tuple[str, str, str]]:
    """(setting, before, after) for everything that differs, in a steady order."""
    keys = sorted((set(before) | set(after)) - set(VOLATILE))
    out = []
    for k in keys:
        a, b = before.get(k), after.get(k)
        if str(a) != str(b):
            out.append((k, "(not set)" if a is None else _val(k, a), "(removed)" if b is None else _val(k, b)))
    return out


def _tone(result: str) -> str:
    r = str(result)
    if r.startswith("success with") or "would stop" in r:
        return "warn"
    if r == "success" or r.endswith(("ready", "nothing to change")):
        return "ok"
    return "fail"


def _section(rep: dict) -> str:
    """One VM's part of a report."""
    dry = bool(rep.get("dry_run"))
    before, after = rep.get("before") or {}, rep.get("after") or {}
    out = [f'<div class="res {_tone(rep.get("result", ""))}">{esc(str(rep.get("result", "")).capitalize())}'
           + (f': {esc(str(rep["error"]))}' if rep.get("error") else "") + "</div>"]
    facts = [("VM", f'{rep.get("vm", "")} (ID {rep.get("vmid", "")})'), ("Node", rep.get("node", "")),
             ("Cluster", rep.get("cluster", "")), ("Started", rep.get("started", "")),
             ("Finished", rep.get("finished", "")),
             ("Changes chosen", ", ".join(rep.get("fixes") or []) or "none"),
             ("Restore point (backup)", rep.get("backup", "")), ("Warning", rep.get("warning", ""))]
    out.append('<div class="card"><table>' + "".join(
        f'<tr><td class="k">{esc(k)}</td><td>{esc(str(v))}</td></tr>' for k, v in facts if v not in ("", None))
        + "</table></div>")
    if rep.get("problems"):
        out.append("<h2>" + ("What would stop a real run" if dry else "Problems") + "</h2><div class=\"card\"><ol>"
                   + "".join(f"<li>{esc(str(p))}</li>" for p in rep["problems"]) + "</ol></div>")
    if rep.get("steps"):
        out.append("<h2>" + ("What a real run would do, in order" if dry else "Order of steps") + "</h2>"
                   '<div class="card"><ol>' + "".join(f"<li>{esc(str(s))}</li>" for s in rep["steps"]) + "</ol></div>")
    ch = config_changes(before, after) if after else []
    if ch:
        out.append("<h2>" + ("Settings that would change" if dry else "Settings changed") + "</h2>"
                   '<div class="card"><table><tr><th>Setting</th><th>Before</th><th>'
                   + ("Would become" if dry else "After") + "</th></tr>" + "".join(
                       f'<tr><td class="k mono">{esc(k)}</td><td class="mono old">{esc(a)}</td>'
                       f'<td class="mono">{esc(b)}</td></tr>' for k, a, b in ch) + "</table></div>")
    elif not rep.get("error"):
        out.append('<p class="muted">No setting of the VM ' + ("would change." if dry else "was changed.") + "</p>")
    if rep.get("network"):
        from .netkeep import describe

        rows = [("Saved before the change", describe(rep["network"]))]
        nr = rep.get("network_restored") or {}
        if nr.get("ok"):
            rows.append(("Put back", "; ".join(nr["ok"])))
        if nr.get("problems"):
            rows.append(("Not put back", "; ".join(nr["problems"])))
        out.append("<h2>Network settings inside Windows</h2><div class=\"card\"><table>" + "".join(
            f'<tr><td class="k">{esc(k)}</td><td>{esc(v)}</td></tr>' for k, v in rows) + "</table></div>")
    if rep.get("tweaks"):
        out.append("<h2>Windows settings</h2><div class=\"card\">" + esc("; ".join(rep["tweaks"])) + "</div>")
    if rep.get("activity"):
        mark = {"ok": "✔", "warn": "!", "error": "✘", "stage": "▸"}
        out.append('<h2>Activity</h2><div class="card"><p class="log">' + esc("\n".join(
            f'{a.get("time", "")}  {mark.get(a.get("level"), "•")} {a.get("text", "")}' for a in rep["activity"]))
            + "</p></div>")
    if before:
        out.append("<h2>Configuration before " + ("the dry run (unchanged)" if dry else "the change") + "</h2>"
                   '<div class="card"><p class="muted">To put a setting back by hand: Proxmox → the VM → Hardware or '
                   "Options.</p><table>" + "".join(
                       f'<tr><td class="k mono">{esc(k)}</td><td class="mono">{esc(_val(k, before[k]))}</td></tr>'
                       for k in sorted(before) if k not in VOLATILE) + "</table></div>")
    return "".join(out)


def _page(title: str, sub: str, body: str) -> str:
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{esc(title)}</title>'
            f"<style>{CSS}</style></head><body><div class=\"page\"><h1>{esc(title)}</h1><p class=\"sub\">{esc(sub)}</p>"
            f'{body}<p class="foot">Made by Ferry {esc(__version__)}. {esc(DISCLAIMER)}</p></div></body></html>')


def fix_html(rep: dict) -> str:
    """The report of one fix run or dry run."""
    kind = "Dry run: nothing was changed" if rep.get("dry_run") else "Fix this VM"
    return _page(f'{kind}: {rep.get("vm", "")}', f'VM {rep.get("vmid", "")} on {rep.get("node", "")}'
                 + (f' · {rep.get("started", "")}' if rep.get("started") else ""), _section(rep))


def queue_html(reps: list[dict], cluster: str = "") -> str:
    """One page for a queue of fixes: a summary table, then every VM's own section."""
    rows = "".join(
        f'<tr><td class="k">{esc(str(r.get("vm", "")))}</td><td>{esc(str(r.get("vmid", "")))}</td>'
        f'<td>{esc(str(r.get("node", "")))}</td><td><span class="res {_tone(r.get("result", ""))}" style="padding:2px 10px">'
        f'{esc(str(r.get("result", "")))}</span></td><td>{esc(str(r.get("error") or r.get("warning") or ""))}</td></tr>'
        for r in reps)
    done = sum(1 for r in reps if str(r.get("result", "")).startswith(("success", "nothing")))
    body = ('<div class="card"><table><tr><th>VM</th><th>ID</th><th>Node</th><th>Result</th><th>Note</th></tr>'
            + rows + "</table></div>"
            + "".join(f'<h2 style="font-size:19px;margin-top:34px">{esc(str(r.get("vm", "")))}</h2>' + _section(r)
                      for r in reps))
    return _page("Fix queue report", f"{done} of {len(reps)} VMs done" + (f" · {cluster}" if cluster else ""), body)
