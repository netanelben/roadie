"""Stage 4 — song list page: set order, download status, store links, bought tick boxes."""

from __future__ import annotations

import html
import logging
import re
from urllib.parse import quote_plus

from .config import PATHS
from .models import read_rows

log = logging.getLogger("buylist")


def store_links(artist: str, title: str, mix: str) -> dict[str, str]:
    q = f"{artist} {title} {mix if mix.lower() != 'original mix' else ''}".strip()
    qq = quote_plus(q)
    return {
        "Beatport": f"https://www.beatport.com/search/tracks?q={qq}",
        "Traxsource": f"https://www.traxsource.com/search?term={qq}",
        "Bandcamp": f"https://bandcamp.com/search?q={qq}&item_type=t",
    }


_CSS = """
:root { --bg:#fafaf9; --fg:#1c1917; --muted:#78716c; --card:#fff; --line:#e7e5e4;
        --ok:#15803d; --warn:#b45309; --bad:#b91c1c; --accent:#2563eb; --chip:#f5f5f4; }
@media (prefers-color-scheme: dark) {
  :root { --bg:#0c0a09; --fg:#f5f5f4; --muted:#a8a29e; --card:#1c1917; --line:#292524;
          --ok:#4ade80; --warn:#fbbf24; --bad:#f87171; --accent:#60a5fa; --chip:#292524; } }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--fg);
       font:15px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, sans-serif; }
main { max-width: 980px; margin: 0 auto; padding: 24px 16px 64px; }
h1 { font-size: 22px; margin: 0 0 4px; }
.sub { color: var(--muted); margin: 0 0 16px; }
.note { background: var(--chip); border-left: 3px solid var(--warn); padding: 10px 12px;
        border-radius: 6px; margin-bottom: 16px; }
.bar { display:flex; gap:12px; flex-wrap:wrap; align-items:center; margin-bottom:12px; }
.bar label { color: var(--muted); }
.row { display:grid; grid-template-columns: 28px 56px 1fr auto; gap: 12px; align-items:center;
       background: var(--card); border:1px solid var(--line); border-radius: 10px;
       padding: 10px 12px; margin-bottom: 8px; }
.row.bought { opacity: .55; }
.pos { color: var(--muted); text-align: right; font-variant-numeric: tabular-nums; }
.cover { width:56px; height:56px; border-radius:6px; object-fit:cover; background:var(--chip); display:block; }
.t { font-weight: 600; }
.a { color: var(--muted); }
.meta { display:flex; gap:6px; flex-wrap:wrap; margin-top:4px; font-size: 13px; }
.chip { background: var(--chip); border-radius: 999px; padding: 1px 8px; }
.chip.ok { color: var(--ok); } .chip.buy { color: var(--bad); font-weight: 600; }
.chip.tr { color: var(--muted); }
.actions { display:flex; gap:6px; flex-wrap:wrap; justify-content:flex-end; align-items:center; }
.actions a { text-decoration:none; color: var(--accent); border:1px solid var(--line);
             border-radius: 6px; padding: 4px 8px; font-size: 13px; white-space: nowrap; }
.actions a:hover { border-color: var(--accent); }
.tick { display:flex; gap:4px; align-items:center; font-size: 13px; color: var(--muted); }
@media (max-width: 640px) {
  .row { grid-template-columns: 24px 48px 1fr; }
  .cover { width:48px; height:48px; }
  .actions { grid-column: 1 / -1; justify-content: flex-start; }
}
"""

_JS = """
const KEY = 'roadie-bought-v1';
let bought = {};
try { bought = JSON.parse(localStorage.getItem(KEY) || '{}'); } catch (e) {}
function save() { try { localStorage.setItem(KEY, JSON.stringify(bought)); } catch (e) {} }
function refresh() {
  const hide = document.getElementById('hide').checked;
  const onlyBuy = document.getElementById('onlybuy').checked;
  let n = 0, total = 0;
  document.querySelectorAll('.row').forEach(r => {
    const id = r.dataset.id, b = !!bought[id];
    r.querySelector('input').checked = b;
    r.classList.toggle('bought', b);
    total++; if (b) n++;
    r.style.display = (hide && b) || (onlyBuy && r.dataset.status !== 'buy') ? 'none' : '';
  });
  document.getElementById('count').textContent = n + ' / ' + total + ' bought';
}
document.querySelectorAll('.row input').forEach(cb => cb.addEventListener('change', e => {
  const id = e.target.closest('.row').dataset.id;
  if (e.target.checked) bought[id] = new Date().toISOString(); else delete bought[id];
  save(); refresh();
}));
['hide', 'onlybuy'].forEach(id => document.getElementById(id).addEventListener('change', refresh));
document.getElementById('export').addEventListener('click', () => {
  const rows = [...document.querySelectorAll('.row')].filter(r => bought[r.dataset.id])
    .map(r => r.dataset.query);
  navigator.clipboard?.writeText(rows.join('\\n'));
  alert(rows.length + ' bought track(s) copied to clipboard');
});
refresh();
"""


def run(title: str = "Song list") -> None:
    rows = read_rows(PATHS.setlist_csv)
    if not rows:
        raise SystemExit(f"no {PATHS.setlist_csv.name} — run `order` first")
    esc = html.escape
    items = []
    n_buy = 0
    synced = False
    for r in rows:
        downloaded = r.get("download_status") == "downloaded"
        purchased = r.get("download_status") == "purchased"
        from_spotify = (r.get("sources") or "").startswith("spotify:")
        synced = synced or from_spotify
        status = "ok" if downloaded or purchased else "buy"
        n_buy += status == "buy"
        cover = PATHS.covers / f"{r['id']}.jpg"
        img = (f'<img class="cover" loading="lazy" src="covers/{esc(r["id"])}.jpg" alt="">'
               if cover.exists() else '<div class="cover"></div>')
        mix = f' <span class="a">({esc(r["mix"])})</span>' if r.get("mix") else ""
        feat = f' <span class="a">feat. {esc(r["featuring"])}</span>' if r.get("featuring") else ""
        key = esc(r.get("key") or "?")
        cam = f" · {esc(r['camelot'])}" if r.get("camelot") else ""
        bpm = esc(r.get("bpm") or "?")
        stat = (f'<span class="chip ok">downloaded · {esc(r.get("download_quality") or "")}</span>'
                if downloaded else f'<span class="chip ok">bought · {esc(r.get("download_quality") or "")}</span>'
                if purchased else '<span class="chip buy">to buy</span>' if from_spotify else '<span class="chip buy">buy — download failed</span>'
                if r.get("download_status") == "failed" else '<span class="chip buy">not downloaded</span>')
        trans = f'<span class="chip tr">{esc(r.get("transition_icon", ""))} {esc(r.get("transition", ""))}</span>'
        links = "".join(f'<a href="{esc(u)}" target="_blank" rel="noopener">{esc(name)}</a>'
                        for name, u in store_links(r["artist"], r["title"], r.get("mix", "")).items())
        url = r.get("spotify_url") or ""
        if from_spotify and re.fullmatch(r"https://open\.spotify\.com/track/[A-Za-z0-9]+", url):
            links = f'<a href="{url}" target="_blank" rel="noopener">Open in Spotify</a>' + links
        query = f"{r['artist']} - {r['title']}" + (f" ({r['mix']})" if r.get("mix") else "")
        items.append(f"""
<div class="row" data-id="{esc(r['id'])}" data-status="{status}" data-query="{esc(query)}">
  <div class="pos">{esc(str(r['position']))}</div>
  {img}
  <div>
    <div><span class="t">{esc(r['title'])}</span>{mix}</div>
    <div class="a">{esc(r['artist'])}{feat}</div>
    <div class="meta"><span class="chip">{key}{cam}</span><span class="chip">{bpm} BPM</span>{stat}{trans}</div>
  </div>
  <div class="actions">{links}<label class="tick"><input type="checkbox"> bought</label></div>
</div>""")

    note = ("<b>Buy WAV (or AIFF), not MP3.</b> Track list from Spotify; key and BPM come from files "
            "you bought. Upload purchases on the set's page." if synced else
            "<b>Buy WAV (or AIFF), not MP3.</b> spotDL downloads are lossy (YouTube Music AAC) — "
            "fine for prep and auditioning, but buy the lossless file for anything you'll play out. "
            "Put purchases in <code>input/purchased/</code> and run <code>python roadie.py import</code>.")
    only = "only show tracks to buy" if synced else "only show tracks that failed to download"
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title><style>{_CSS}</style></head>
<body><main>
<h1>{esc(title)}</h1>
<p class="sub">{len(rows)} tracks in set order · {n_buy} need buying · <span id="count"></span></p>
<div class="note">{note}</div>
<div class="bar">
  <label><input type="checkbox" id="onlybuy"> {only}</label>
  <label><input type="checkbox" id="hide"> hide bought</label>
  <button id="export" type="button">copy bought list</button>
</div>
{''.join(items)}
</main><script>{_JS}</script></body></html>"""
    PATHS.buylist_html.write_text(page, encoding="utf-8")
    log.info("wrote %s (%d tracks, %d to buy)", PATHS.buylist_html, len(rows), n_buy)
