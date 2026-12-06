"""Assemble an offline Korean handoff. Run on the source side with markdown-it-py."""
import argparse
import csv
import hashlib
import json
from html import escape
from pathlib import Path
import subprocess
import sys
import zipfile

from markdown_it import MarkdownIt


DOC = Path(__file__).resolve().parents[1]
CHAPTERS = {
    'START_HERE': '처음 읽기', '01-merge': '소스 병합', '02-file-map': '기능별 파일 지도',
    '03-runtime-data': '데이터 이식', '04-acceptance': '파일 검수', '05-luna-terra': 'Luna · Terra',
    'VERIFICATION': '검증 기록',
}
TOOLS = ['build_kit.py', 'port_plan.py', 'install_profile_seed.py', 'snapshot_profile.py',
         'check_oracle_contract.sql',
         'tools/make_delivery.py']
ARCHIVE_NAME = 'yield-harness-port-58ad8ee7.zip'


def guide(files, changes):
    md = MarkdownIt('commonmark', {'html': False}).enable('table')
    chapters, links = [], []
    for key, label in CHAPTERS.items():
        body = md.render((DOC / (key + '.md')).read_text())
        for target in CHAPTERS:
            body = body.replace(f'href="{target}.md"', f'href="#{target}"')
        body = body.replace('href="FILES.tsv"', 'href="#catalog"').replace('href="CHECKPOINT-144.tsv"', 'href="#changes"')
        chapters.append(f'<article id="{key}">{body}</article>')
        links.append(f'<a href="#{key}">{escape(label)}</a>')
    rows = [[r[k] for k in ('path', 'class', 'role', 'destination', 'mode', 'sha256')] for r in files]
    # Escape HTML syntax inside serialized data before embedding in a script tag.
    data = json.dumps(rows, ensure_ascii=False, separators=(',', ':')).replace('<', r'\u003c')
    header = """<!DOCTYPE html><html lang="ko"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>수율 하네스 · 사내 이식 설명서</title>
<style>*{box-sizing:border-box}html{scroll-padding-top:1rem}body{margin:0;color:#20332c;background:#fafbf8;font:16px/1.7 system-ui,sans-serif}
header{padding:2rem max(5vw,1rem) 1.5rem;background:#183b30;color:white}header strong{font-size:1.7rem}
nav,main{max-width:1140px;margin:auto;padding:1rem}nav{display:flex;flex-wrap:wrap;gap:.4rem 1.3rem}a{color:#12604c}
article,section{padding:1.5rem 0;border-top:1px solid #c5d3ca;overflow-x:auto}h1,h2,h3{line-height:1.4;color:#133c2d}h1{font-size:1.7rem}h2{font-size:1.25rem;margin-top:2rem}
pre{padding:1rem;background:#edf2ed;overflow:auto;line-height:1.5}code{font-family:ui-monospace,monospace;font-size:.9em;overflow-wrap:anywhere}
table{border-collapse:collapse;width:100%;font-size:.92rem}th,td{border-bottom:1px solid #d5ddd6;padding:.5rem;text-align:left;vertical-align:top}th{background:#e9f0eb}p,li{overflow-wrap:anywhere}
input,select,button{font:inherit;padding:.35rem .65rem;margin:0 .4rem .4rem 0}input{width:min(100%,440px)}#catalog td:first-child{overflow-wrap:anywhere;width:38%}#catalog small{display:block;color:#45564e}#catalog label{display:inline-block}button:disabled{opacity:.45}
@media print{nav,#catalog{display:none}article{break-before:page}pre{white-space:pre-wrap}}</style>
<header><strong>수율 분석 하네스 · 사내 이식 설명서</strong><div>기준 커밋 58ad8ee7</div></header>"""
    catalog = """<section id="catalog"><h1>반입 파일 찾아보기</h1><p>경로 또는 기능 이름을 입력한다. 목적지, 권한과 SHA-256은 파일의 상세를 열어 확인한다.</p>
<label>파일 검색 <input id="query" type="search" placeholder="예: 수율일보, map_intent.py"></label>
<label>구분 <select id="kind"><option value="">전체</option><option>required</option><option>test</option><option>optional</option><option>docs</option></select></label>
<div aria-live="polite" id="count"></div><table><thead><tr><th>원본 파일</th><th>구분</th><th>역할과 목적지</th></tr></thead><tbody id="fileRows"></tbody></table>
<button id="prev">이전</button><button id="next">다음</button></section>"""
    script = """<script>
const files=JSON.parse(document.getElementById('file-data').textContent);
const el=id=>document.getElementById(id);let page=0;const size=40;
function show(){const q=el('query').value.trim().toLowerCase(),kind=el('kind').value;
const items=files.filter(r=>(!kind||r[1]===kind)&&(!q||[r[0],r[2],r[3]].some(x=>x.toLowerCase().includes(q))));
const pages=Math.max(1,Math.ceil(items.length/size));page=Math.min(page,pages-1);el('count').textContent=items.length+'개 · '+(page+1)+' / '+pages+'쪽';el('fileRows').replaceChildren();
for(const [path,category,role,dest,mode,hash] of items.slice(page*size,(page+1)*size)){
 const row=el('fileRows').insertRow();row.insertCell().textContent=path;row.insertCell().textContent=category;
 const details=document.createElement('details'),summary=document.createElement('summary');summary.textContent=role;details.append(summary);
 const info=document.createElement('small');info.textContent=dest+' · '+mode+' · SHA-256 '+hash;details.append(info);row.insertCell().append(details)}
el('prev').disabled=page===0;el('next').disabled=page===pages-1}
el('query').oninput=el('kind').onchange=()=>{page=0;show()};el('prev').onclick=()=>{page--;show()};el('next').onclick=()=>{page++;show()};show();
</script></body></html>"""
    change_rows = ''.join('<tr>' + ''.join(f'<td>{escape(row[k])}</td>' for k in
                          ('status', 'path', 'in_source', 'role', 'transfer')) + '</tr>' for row in changes)
    change_table = ('<section id="changes"><h1>마지막 커밋의 변경 144개</h1>'
                    '<p>A 추가 · M 수정 · D 삭제. 반입 여부는 현재 source.tar.gz 기준이다.</p>'
                    '<table><thead><tr><th>변경</th><th>경로</th><th>반입</th><th>역할</th><th>처리</th>'
                    '</tr></thead><tbody>' + change_rows + '</tbody></table></section>')
    return (header+'<nav>'+' '.join(links)+' <a href="#catalog">파일 검색</a> <a href="#changes">마지막 변경 144개</a></nav><main>'+
            ''.join(chapters)+catalog+change_table+'</main><script type="application/json" id="file-data">'+data+'</script>'+script).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--source', type=Path, required=True)
    ap.add_argument('--out', type=Path, required=True)
    a = ap.parse_args()
    subprocess.run([sys.executable, str(DOC/'build_kit.py'), 'verify', '--archive', str(a.source),
                    '--inventory', str(DOC/'FILES.tsv')], check=True)
    a.out.mkdir(parents=True, exist_ok=True)
    with (DOC/'FILES.tsv').open() as f:
        files = list(csv.DictReader(f, delimiter='\t'))
    names = [key + '.md' for key in CHAPTERS] + TOOLS + ['FILES.tsv', 'CHECKPOINT-144.tsv']
    names += [p.relative_to(DOC).as_posix() for p in sorted((DOC/'profile-seed').rglob('*.md'))]
    members = {name: (DOC/name).read_bytes() for name in names}
    with (DOC/'CHECKPOINT-144.tsv').open(encoding='utf-8') as src:
        changes = list(csv.DictReader(src, delimiter='\t'))
    members.update({'source.tar.gz': a.source.read_bytes(), 'guide.html': guide(files, changes)})
    members['SHA256SUMS'] = ''.join(f'{digest(data)}  {name}\n' for name,data in sorted(members.items())).encode()
    target = a.out / ARCHIVE_NAME
    with zipfile.ZipFile(target, 'w') as z:
        for name,data in sorted(members.items()):
            info = zipfile.ZipInfo(name, date_time=(1980,1,1,0,0,0))
            info.external_attr = 0o100644 << 16
            compression = zipfile.ZIP_STORED if name.endswith('.gz') else zipfile.ZIP_DEFLATED
            z.writestr(info, data, compress_type=compression)
    checksum = digest(target.read_bytes())
    target.with_suffix('.zip.sha256').write_text(f'{checksum}  {target.name}\n')
    (a.out/'guide.html').write_bytes(members['guide.html'])
    print(f'{checksum}  {target.name} ({target.stat().st_size:,} bytes)')


if __name__ == '__main__':
    main()
