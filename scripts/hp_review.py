"""Offline review. Supply decisions.jsonl.gz, crops.tar and optional labels.json in one directory."""

import argparse
import csv
import gzip
import json
import re
import tarfile
from collections import Counter
from pathlib import Path


def build(root):
    labels = root / "labels.json"
    exact_file = root / "fractions.json"
    fractions = (
        json.loads(exact_file.read_text(encoding="utf-8"))
        if exact_file.exists()
        else {}
    )
    truth = json.loads(labels.read_text(encoding="utf-8")) if labels.exists() else {}
    replay_file = root / "replay.json"
    replay = {}
    if replay_file.exists():
        replay = {
            r["id"]: r["replay"]["effective"]
            for r in json.loads(replay_file.read_text(encoding="utf-8"))
        }
    rows = []
    thumbs = root / "thumbs"
    thumbs.mkdir(exist_ok=True)
    with (
        gzip.open(root / "decisions.jsonl.gz") as logs,
        tarfile.open(root / "crops.tar") as crops,
    ):
        files = {f.name: f for f in crops if f.isfile()}
        for line in logs:
            r = json.loads(line)
            if not {"threshold", "difference", "conflict"}.intersection(r["reasons"]):
                continue
            name = r["id"].replace(":", "-") + ".png"
            if not re.fullmatch(r"[-a-zA-Z0-9_]+\.png", name):
                raise ValueError(name)
            f = files.get(name)
            if f:
                (thumbs / name).write_bytes(crops.extractfile(f).read())
            label = truth.get(r["id"])
            fraction = fractions.get(r["id"])
            wrong_pair = bool(fraction and r["hp"] and fraction != r["hp"])
            wrong = []
            if label in ("low", "ok"):
                for key in ("reported", "local", "effective"):
                    if r[key] is not None and (r[key] < 45) != (label == "low"):
                        wrong.append(key)
            new = replay.get(r["id"])
            rows.append(
                dict(
                    **r,
                    fraction=fraction,
                    wrong_pair=wrong_pair,
                    replay=new,
                    missed=new is not None
                    and label in ("ok", "low")
                    and (new < 45) != (label == "low"),
                    thumb="thumbs/" + name if f else "",
                    label=label or "",
                    wrong=",".join(wrong),
                )
            )
    rows.sort(
        key=lambda r: (
            not r["wrong"],
            not r["wrong_pair"],
            "threshold" not in r["reasons"],
            "difference" not in r["reasons"],
        )
    )
    for file, items in [
        ("cases", rows),
        ("verified", [r for r in rows if r["wrong"] or r["wrong_pair"]]),
    ]:
        with (root / (file + ".csv")).open(
            "w", encoding="utf-8-sig", newline=""
        ) as out:
            writer = csv.DictWriter(out, fieldnames=rows[0].keys() if rows else ["id"])
            writer.writeheader()
            writer.writerows(items)
    (root / "review.html").write_text(
        PAGE.replace(
            "DATASET", json.dumps(rows, ensure_ascii=False).replace("<", r"\u003c")
        ),
        encoding="utf-8",
    )
    print(
        len(rows),
        sum(not r["thumb"] for r in rows),
        Counter(r["label"] for r in rows),
        Counter(k for r in rows for k in r["wrong"].split(",") if k),
    )


PAGE = """<!doctype html><meta charset=utf-8><title>HP 错题本</title>
<style>body{max-width:1080px;margin:24px auto;background:#101720;color:#e2edf9;font:16px/1.7 system-ui}
section{display:flex;gap:20px;align-items:center;border-bottom:1px solid #394451;padding:12px}
img{width:480px}button,input,select{font:inherit;margin:6px}header{position:sticky;top:0;background:#101720}b{color:#ffbd78}</style>
<h1>血量识别错题本</h1>低血线 &lt;45% · reported 模型 / local 本地 / effective 最终读数 · 数字错误单列
<header><select id="filter"><option value="">全部候选</option><option value="effective">线上最终误判</option><option value="missed">新版回放误判</option><option value="reported">模型误判</option><option value="local">本地误判</option><option value="pending">未核定</option></select>
<input id="search" placeholder="批次、事件、来源"><button id="back">上一页</button><button id="next">下一页</button><span id="count"></span></header>
<main></main><script>
const rows=DATASET, el=id=>document.getElementById(id);
el('filter').add(new Option('线上模型数字错误','pair'));
function draw(p){
 const key=el('filter').value,q=el('search').value;
 const a=rows.filter(r=>(key==='pair'?r.wrong_pair:key==='missed'?r.missed:key==='pending'?!r.wrong&&!r.fraction:r.wrong.includes(key))&&[r.id,r.event,r.local_source,r.reasons].join(' ').includes(q));
 const total=Math.max(1,Math.ceil(a.length/30));p=Math.max(1,Math.min(p,total));
 el('count').textContent=a.length+' 条  '+p+' / '+total;
 el('back').onclick=()=>draw(p-1);el('next').onclick=()=>draw(p+1);
 const m=document.querySelector('main');m.replaceChildren();
 for(const r of a.slice(30*p-30,p*30)){
 const s=document.createElement('section'),i=new Image(),d=document.createElement('div'),b=document.createElement('b');
 if(r.thumb)i.src=r.thumb;i.alt='缺图';i.loading='lazy';
 d.style.whiteSpace='pre-line';d.textContent=[r.id+'  #'+r.event,
 '模型 '+r.reported+' / 本地 '+r.local+' ('+r.local_source+') / 最终 '+r.effective,
 ...(r.selected ? ['置信度 '+(r.hp_confidence??'未知')+' / 阈值 '+r.threshold+' / 采用 '+r.selected] : []),
 r.reasons.join(' · ')+'   '+({ok:'≥45%',low:'低血',unknown:'无法判读'}[r.label]||(r.fraction?'已核数字':'待复核'))+' '].join('\\n');
 if(r.fraction)d.append(document.createTextNode(' 模型 '+(r.hp?.join('/')||'未读出')+' / 核对 '+r.fraction.join('/')+' '));
 b.textContent=r.wrong?'误判 '+r.wrong:'';d.append(b);
 if(r.replay!==null)d.append(document.createTextNode(' 新版 '+r.replay+'%'+(r.missed?' ⚠':'')));
 s.append(i,d);m.append(s)}
 scrollTo(0,0)}
 el('filter').onchange=el('search').oninput=()=>draw(1);draw(1)</script>"""

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    build(parser.parse_args().root)
