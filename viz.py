#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CodeGraph subgraph visualizer (lives OUTSIDE the project on purpose).
Reads .codegraph/codegraph.db (nodes/edges), extracts the N-hop subgraph
around a symbol query, and renders it as a self-contained HTML (vis-network).

Usage:
  python D:\\codegraph\\viz\\viz.py <project-root> <query> [--depth 1] [--max-nodes 300] [--out out.html] [--open]

Examples:
  python D:\\codegraph\\viz\\viz.py D:\\PycharmProjects\\cxmis admission
  python D:\\codegraph\\viz\\viz.py D:\\PycharmProjects\\cxmis master_agent --depth 2
  python D:\\codegraph\\viz\\viz.py D:\\PycharmProjects\\cxmis "" --depth 0 --max-nodes 500   # kind-filtered whole-project view

Nothing is written into the project; output defaults to D:\\codegraph\\viz\\.
"""
import argparse, json, os, sqlite3, sys, webbrowser, glob

KIND_COLORS = {
    "class": "#4e79a7", "interface": "#6b9bd2", "function": "#f28e2b",
    "method": "#e15759", "route": "#76b7b2", "import": "#b07aa1",
    "variable": "#bab0ac", "constant": "#ff9da7", "property": "#59a14f",
    "type_alias": "#9c755f", "file": "#8c8c8c", "default": "#d4b106",
}
# Edge kinds to drop by default (noise).
NOISE_EDGES = {"import"}

def find_db(root):
    for p in (os.path.join(root, ".codegraph", "codegraph.db"),
              os.path.join(root, "..", ".codegraph", "codegraph.db")):
        if os.path.isfile(p):
            return p
    hits = glob.glob(os.path.join(root, "**", ".codegraph", "codegraph.db"), recursive=True)
    return hits[0] if hits else None

def main():
    ap = argparse.ArgumentParser(description="CodeGraph subgraph visualizer (out-of-project)")
    ap.add_argument("project", help="project root containing .codegraph/codegraph.db")
    ap.add_argument("query", nargs="?", default="", help="symbol/file name to seed the graph (empty = whole project)")
    ap.add_argument("--depth", type=int, default=1, help="hop depth around seed nodes (default 1)")
    ap.add_argument("--max-nodes", type=int, default=300, help="cap on included nodes (default 300)")
    ap.add_argument("--out", help="output html path (default D:\\codegraph\\viz\\<query>.html)")
    ap.add_argument("--open", action="store_true", help="open in browser after writing")
    args = ap.parse_args()

    db = find_db(os.path.abspath(args.project))
    if not db:
        sys.exit(f"codegraph.db not found under {args.project}. Run `codegraph index` first.")
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    cur = con.cursor()

    # ---- seed nodes -------------------------------------------------
    if args.query.strip():
        like = f"%{args.query.strip()}%"
        rows = cur.execute("""
            SELECT id, kind, name, qualified_name, file_path, start_line, end_line
            FROM nodes
            WHERE name LIKE ? OR qualified_name LIKE ? OR file_path LIKE ?
            ORDER BY length(name) LIMIT 2000
        """, (like, like, like)).fetchall()
    else:
        rows = cur.execute("""
            SELECT id, kind, name, qualified_name, file_path, start_line, end_line
            FROM nodes WHERE kind NOT IN ('import','variable','constant')
            LIMIT 2000
        """).fetchall()
    if not rows:
        sys.exit(f"No nodes match query: {args.query!r}")

    seeds = {r[0] for r in rows}
    included = set(seeds)
    front = set(seeds)
    for _ in range(max(0, args.depth)):
        nxt = set()
        for sid in list(front):
            for (tid,) in cur.execute("SELECT target FROM edges WHERE source=? AND kind NOT IN ('import')", (sid,)):
                if tid not in included:
                    nxt.add(tid); included.add(tid)
            for (sid2,) in cur.execute("SELECT source FROM edges WHERE target=? AND kind NOT IN ('import')", (sid,)):
                if sid2 not in included:
                    nxt.add(sid2); included.add(sid2)
        front = nxt
        if not front or len(included) >= args.max_nodes:
            break

    # ---- slice edges to the included set ---------------------------
    edges = []
    seen = set()
    for s, t, k, ln in cur.execute(
        "SELECT source, target, kind, line FROM edges WHERE kind NOT IN ('import')"):
        if s in included and t in included and (s, t, k) not in seen:
            seen.add((s, t, k)); edges.append((s, t, k, ln))

    nodes = {r[0]: {"kind": r[1], "name": r[2], "qualified": r[3], "file": r[4],
                    "lines": f"{r[5]}-{r[6]}"} for r in rows if r[0] in included}
    # nodes found only via hops need names too
    ids = [i for i in included - set(nodes)]
    if ids:
        for r in cur.execute("SELECT id,kind,name,qualified_name,file_path,start_line,end_line FROM nodes WHERE id IN (%s)" % ",".join("?"*len(ids)), ids):
            nodes[r[0]] = {"kind": r[1], "name": r[2], "qualified": r[3], "file": r[4], "lines": f"{r[5]}-{r[6]}"}
    con.close()

    # cap + keep seeds preferred
    if len(nodes) > args.max_nodes:
        keep = set(seeds & set(nodes))
        for nid in list(nodes):
            if len(keep) >= args.max_nodes: break
            if nid not in keep:
                keep.add(nid)
        nodes = {k: v for k, v in nodes.items() if k in keep}
        edge_ids = set(nodes)
        edges = [e for e in edges if e[0] in edge_ids and e[1] in edge_ids]

    if not nodes:
        sys.exit("Empty subgraph after capping.")

    out = args.out or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   (args.query.strip().replace(" ", "_") or "all") + ".html")
    build_html(out, nodes, edges)
    print(f"Nodes: {len(nodes)}  Edges: {len(edges)}")
    print(f"Wrote: {out}")
    if args.open:
        webbrowser.open("file://" + out.replace("\\", "/"))

def build_html(out, nodes, edges):
    nlist, elist = [], []
    for nid, n in nodes.items():
        nlist.append({"id": nid, "label": n["name"], "title": f"{n['qualified']}\\n{n['file']}:{n['lines']}",
                      "color": KIND_COLORS.get(n["kind"], KIND_COLORS["default"]),
                      "kind": n["kind"], "file": n["file"], "lines": n["lines"], "qualified": n["qualified"]})
    for s, t, k, ln in edges:
        elist.append({"from": s, "to": t, "label": "" if k == "calls" else k, "kind": k, "line": ln})
    data = {"nodes": nlist, "edges": elist}

    html = """<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8">
<title>CodeGraph subgraph</title>
<script src="https://unpkg.com/vis-network@9.1.9/standalone/umd/vis-network.min.js"></script>
<style>
html,body{margin:0;height:100%;font-family:'Segoe UI',system-ui,sans-serif;background:#1e1e2e;color:#cdd6f4}
#toolbar{position:fixed;top:0;left:0;right:0;height:44px;background:#181825;border-bottom:1px solid #313244;
  display:flex;align-items:center;gap:10px;padding:0 12px;z-index:10}
#toolbar input#search{width:220px;background:#313244;border:1px solid #45475a;color:#cdd6f4;padding:4px 8px;border-radius:4px}
#toolbar label{font-size:12px;display:flex;align-items:center;gap:3px}
#stats{font-size:12px;color:#a6adc8}
#net{position:fixed;top:44px;left:0;right:0;bottom:0}
#detail{position:fixed;right:0;bottom:0;width:320px;max-height:38%;overflow:auto;background:#181825;
  border:1px solid #313244;border-radius:6px 0 0 0;padding:10px;font-size:12px;display:none;z-index:20}
#detail h4{margin:0 0 6px}#detail code{color:#a6e3a1;word-break:break-all}
select#kindFilter{margin-left:auto}
</style></head><body>
<div id="toolbar">
  <input id="search" placeholder="过滤节点名…">
  <select id="kindFilter"><option value="">全部节点类型</option></select>
  <span id="stats"></span>
</div>
<div id="net"></div>
<div id="detail"></div>
<script>
const DATA = __DATA__;
const byKind = {};
for (const n of DATA.nodes) byKind[n.kind] = (byKind[n.kind]||0)+1;
const sel = document.getElementById('kindFilter');
Object.keys(byKind).sort().forEach(k=>{const o=document.createElement('option');o.value=k;o.textContent=k+' ('+byKind[k]+')';sel.add(o)});
document.getElementById('stats').textContent = DATA.nodes.length + ' 节点 / ' + DATA.edges.length + ' 边';
const container = document.getElementById('net');
const ds = new vis.DataSet(DATA.nodes);
const es = new vis.DataSet(DATA.edges.map(e=>({...e,arrows:'to'})));
const net = new vis.Network(container,{nodes:ds,edges:es},{
  physics:{solver:'forceAtlas2Based',forceAtlas2Based:{gravitationalConstant:-60,springLength:90}},
  nodes:{shape:'dot',size:12,font:{color:'#cdd6f4',size:12}},
  edges:{font:{size:9,color:'#7f849c'},color:{color:'#585b70',opacity:.5},smooth:{type:'continuous'}},
  interaction:{hover:true, tooltipDelay:120, hideEdgesOnDrag:true}
});
function applyFilters(){
  const q = document.getElementById('search').value.toLowerCase();
  const k = sel.value;
  ds.forEach(n=>{const show=(!q||n.label.toLowerCase().includes(q)||n.file.toLowerCase().includes(q))&&(!k||n.kind===k);ds.update({id:n.id,hidden:!show})});
  es.forEach(e=>{const a=ds.get(e.from),b=ds.get(e.to);es.update({id:e.id,hidden:!(a&&b&&!a.hidden&&!b.hidden)})});
}
document.getElementById('search').addEventListener('input',applyFilters);
sel.addEventListener('change',applyFilters);
net.on('click',p=>{
  const ids=p.nodes;
  if(!ids||!ids.length){document.getElementById('detail').style.display='none';return}
  const n=ds.get(ids[0]); if(!n)return;
  document.getElementById('detail').innerHTML='<h4>'+n.label+'</h4><code>'+n.kind+'</code><br>'+
    '<b>qualified:</b> <code>'+n.qualified+'</code><br><b>file:</b> <code>'+n.file+':'+n.lines+'</code>';
  document.getElementById('detail').style.display='block';
});
</script></body></html>"""
    html = html.replace("__DATA__", json.dumps(data, ensure_ascii=False))
    with open(out, "w", encoding="utf-8") as f:
        f.write(html)

if __name__ == "__main__":
    main()