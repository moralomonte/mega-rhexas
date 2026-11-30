#!/usr/bin/env python3
"""Assemble worker/static/index.html from the pre-rebuild dashboard source."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "scripts" / "dashboard-restore"
OLD = ROOT / "dashboard" / "static" / "index.html"
OUT = ROOT / "src" / "rhexas" / "worker" / "static" / "index.html"
LAYOUT = ASSETS / "layout.css"
MOCK = ASSETS / "mock.css"
HEX = ASSETS / "hex_panel.html"

# Committed worker/static/index.html is what the app serves. This script is optional
# maintenance when dashboard/static/index.html changes; run it only after updating ASSETS.

NA_OE = (
    '<div class="na"><b>Not in this build</b>'
    "Odd vs even transit curves are not sent by the worker API."
    "<br>Only <code>odd_even_sigma</code> is available when present.</div>"
)
NA_SEC = (
    '<div class="na"><b>Not in this build</b>'
    "Secondary eclipse curves are not sent by the worker API."
    "<br>Only <code>sec_sigma</code> is available when present.</div>"
)
NA_CEN = (
    '<div class="na"><b>Not in this build</b>'
    "Centroid shift series are not available in v0.9.7.</div>"
)
NA_DSS = (
    '<div class="na" style="height:200px"><b>Not in this build</b>'
    "<code>/api/cutout</code> is unavailable on the worker dashboard.</div>"
)

HEX_JS = r"""
// ===== hex grid (live batch view) =====
const HEX_HIT=[];let hexCells=[],hexView=null,hexReplay=[],hexSel=null,hexPlaying=false,hexSpeed=1,hexIdx=0,hexTimer=null,hexLive=false,hexSector=null,hexUnit=null,hexCatalog=null,hexTok=0;
const hexTip=document.createElement('div');hexTip.className='htip';document.body.appendChild(hexTip);
function hexPlan(n,cssW){const pad=10,inner=Math.max(1,cssW-pad*2),maxR=12;let cols=Math.ceil(n/maxR);cols=Math.min(n,Math.max(cols,Math.floor(inner/22)));const w=inner/(cols+.5),h=w*1.5/1.7,r=w/1.7*.92,rows=Math.ceil(n/cols);return{cols,rows,w,h,r,pad,cssH:Math.ceil(pad*2+rows*h),cssW};}
function hexHits(n,plan,sc){HEX_HIT.length=0;const{cols,rows,w,h,r,pad}=plan;let i=0;for(let row=0;row<rows&&i<n;row++){const off=(row%2)?w/2:0;for(let col=0;col<cols&&i<n;col++,i++){HEX_HIT.push({i,cx:(pad+off+col*w+w/2)*sc,cy:(pad+row*h+h/2)*sc,r:r*sc});}}}
function hexColor(cell){switch(cell.state){case 'downloading':return '#7c5cff';case 'searching':return '#22d3ee';case 'candidate':return '#c084fc';case 'error':return '#f87171';case 'signal':{const s=typeof cell.sde==='number'?cell.sde:0,t=Math.min(1,Math.max(0,s/24));return `rgb(${120+120*t|0},${180-80*t|0},${40+80*t|0})`;}case 'quiet':return '#1f7a5a';default:return 'rgba(255,255,255,.12)';}}
function drawHex(mask){const cv=$('hexc');if(!cv)return;const plan=hexPlan(hexCells.length||1,cv.clientWidth||800);cv.style.height=plan.cssH+'px';const[x,w,h]=setup(cv);const ctx=x;const sc=w/plan.cssW;hexHits(hexCells.length,plan,sc);ctx.clearRect(0,0,w,h);hexCells.forEach((cell,idx)=>{const hit=HEX_HIT[idx];if(!hit)return;let st=cell.state;if(mask){const m=mask[cell.tic];st=m||(st==='downloading'||st==='searching'?st:'queued');}const fill=hexColor({...cell,state:st});const rad=hit.r;ctx.beginPath();for(let k=0;k<6;k++){const ang=Math.PI/3*k-Math.PI/6,px=hit.cx+rad*Math.cos(ang),py=hit.cy+rad*Math.sin(ang);k?ctx.lineTo(px,py):ctx.moveTo(px,py);}ctx.closePath();ctx.fillStyle=fill;ctx.fill();if(hexSel===cell.tic){ctx.strokeStyle='#fff';ctx.lineWidth=2;ctx.stroke();}if(st==='candidate'){ctx.shadowColor='#c084fc';ctx.shadowBlur=8;ctx.stroke();ctx.shadowBlur=0;}});}
function miniAxes(ctx,w,h,pad){ctx.strokeStyle='rgba(255,255,255,.12)';ctx.fillStyle='#6b7398';ctx.font='9px Segoe UI';for(let i=0;i<=3;i++){const y=pad.t+(h-pad.t-pad.b)*i/3;ctx.beginPath();ctx.moveTo(pad.l,y);ctx.lineTo(w-pad.r,y);ctx.stroke();}for(let i=0;i<=4;i++){const x=pad.l+(w-pad.l-pad.r)*i/4;ctx.beginPath();ctx.moveTo(x,pad.t);ctx.lineTo(x,h-pad.b);ctx.stroke();}}
function drawMiniBars(cv,counts,edges,label){const[x,w,h]=setup(cv);const pad={l:28,r:6,t:14,b:18};x.clearRect(0,0,w,h);miniAxes(x,w,h,pad);if(!counts.length){x.fillStyle='#8b93b8';x.fillText('no data',w/2-20,h/2);return;}const mx=Math.max(1,...counts),bw=(w-pad.l-pad.r)/counts.length;x.fillStyle='#6b7398';x.fillText(label,pad.l,10);counts.forEach((c,i)=>{const bh=(h-pad.t-pad.b)*c/mx;x.fillStyle='#7c5cff';x.fillRect(pad.l+i*bw+1,h-pad.b-bh,bw-1.5,bh);});}
function drawMiniScatter(cv,pts){const[x,w,h]=setup(cv);const pad={l:32,r:8,t:14,b:20};x.clearRect(0,0,w,h);miniAxes(x,w,h,pad);if(!pts.length){x.fillStyle='#8b93b8';x.fillText('no data',w/2-20,h/2);return;}const ds=pts.map(p=>Math.abs(p[1])).sort((a,b)=>a-b);const y1=ds[Math.floor(ds.length*.98)]||Math.max(...ds),y0=ds[Math.floor(ds.length*.02)]||0;const maxP=Math.max(...pts.map(p=>p[0]),.001);let off=0;pts.forEach(p=>{const depth=Math.abs(p[1]);let y=depth>y1?pad.t+4:pad.t+(1-(depth-y0)/(y1-y0||1))*(h-pad.t-pad.b);if(depth>y1)off++;const px=pad.l+(p[0]/maxP)*(w-pad.l-pad.r);x.fillStyle=depth>y1?'#fbbf24':'#f472b6';x.fillRect(px-2,y-2,4,4);});if(off)x.fillText(`▲ ${off} off-scale`,w-pad.r-70,pad.t+10);}
function drawMiniLine(cv,series){const[x,w,h]=setup(cv);const pad={l:32,r:8,t:14,b:20};x.clearRect(0,0,w,h);miniAxes(x,w,h,pad);if(!series.length){x.fillStyle='#8b93b8';x.fillText('no data',w/2-20,h/2);return;}const maxT=Math.max(...series.map(p=>p[0]),1),maxN=Math.max(...series.map(p=>p[1]),1);x.strokeStyle='#22d3ee';x.lineWidth=1.6;x.beginPath();series.forEach((p,i)=>{const px=pad.l+(p[0]/maxT)*(w-pad.l-pad.r),py=h-pad.b-(p[1]/maxN)*(h-pad.t-pad.b);i?x.lineTo(px,py):x.moveTo(px,py);});x.stroke();x.fillStyle='#6b7398';x.fillText('cumulative',pad.l,h-4);}
function paintHexView(data){hexView=data;hexCells=data.tics||[];hexReplay=data.replay||[];hexLive=!!data.live;$('rp_scrub').max=String(Math.max(0,hexReplay.length-1));$('rp_scrub').value=String(hexIdx);$('rp_lbl').textContent=hexReplay.length?`${hexIdx} / ${hexReplay.length}`:'0 / 0';const g=data.graphs||{};drawHex(hexMask());drawMiniBars($('m_sde'),(g.sde_hist||{}).counts||[],[],'SDE');drawMiniBars($('m_per'),(g.period_hist||{}).counts||[],[],'period [d]');drawMiniScatter($('m_sc'),g.depth_period||[]);drawMiniLine($('m_tl'),g.processed_timeline||[]);}
function hexMask(){if(hexPlaying||hexIdx>0){const cut=hexReplay.slice(0,hexIdx+(hexPlaying?0:1)),map={};cut.forEach(ev=>{map[ev.tic]=ev.state;});return map;}return hexLive?null:{};}
async function loadHexView(){if(hexSector==null||hexUnit==null)return;const tok=++hexTok;const res=await fetch(`/api/batches/view?sector=${hexSector}&unit=${hexUnit}`,{cache:'no-store'});if(tok!==hexTok||!res.ok)return;paintHexView(await res.json());if(hexSel)pickHexStar(hexSel);else if(ST.display&&ST.display.tic)pickHexStar(ST.display.tic);}
function pickHexStar(tic){hexSel=tic;const cell=hexCells.find(c=>c.tic===tic);$('sel_tic').textContent='TIC '+tic;$('sel_tic2').textContent='TIC '+tic;if(!cell){$('sel_tag').textContent='–';$('sel_rows').innerHTML='';return;}$('sel_tag').textContent=cell.state==='candidate'?'signal · unverified':cell.state;const bits=[];if(cell.period!=null)bits.push(`<div><span>Period</span><b>${Number(cell.period).toFixed(4)} d</b></div>`);if(cell.depth!=null)bits.push(`<div><span>Depth</span><b>${Math.round(Math.abs(cell.depth)*1e6)} ppm</b></div>`);if(cell.sde!=null)bits.push(`<div><span>SDE</span><b>${Number(cell.sde).toFixed(1)}</b></div>`);$('sel_rows').innerHTML=bits.join('');fetch(`/api/star?tic=${tic}&sector=${hexSector}&unit=${hexUnit}`,{cache:'no-store'}).then(r=>r.ok?r.json():null).then(st=>{if(!st||!st.available){plot($('sel_lc'),[]);plot($('sel_fd'),[]);const[x,w,h]=setup($('sel_lc'));if(x){x.fillStyle='#8b93b8';x.fillText('Light curve not on disk for this star.',w/2-110,h/2);}return;}if(st.period){$('sel_tag').textContent=st.label||$('sel_tag').textContent;const row=$('sel_rows');if(st.snr!=null)row.innerHTML+=`<div><span>SNR</span><b>${Number(st.snr).toFixed(1)}</b></div>`;}if(st.raw&&st.raw[0]&&st.raw[0].length)plot($('sel_lc'),[{x:st.raw[0],y:st.raw[1],c:'#a5b4fc',dots:1,r:1.6}],{});else{plot($('sel_lc'),[]);const[x,w,h]=setup($('sel_lc'));x.fillStyle='#8b93b8';x.fillText('Light curve not on disk for this star.',w/2-110,h/2);}if(st.fold&&st.fold[0]&&st.fold[0].length)plot($('sel_fd'),[{x:st.fold[0],y:st.fold[1],c:'#22d3ee',dots:1,r:2}],{});else plot($('sel_fd'),[]);}).catch(()=>{});drawHex(hexMask());}
$('hexc').addEventListener('mousemove',ev=>{const cv=$('hexc'),rect=cv.getBoundingClientRect(),sx=(ev.clientX-rect.left)*(cv.width/rect.width),sy=(ev.clientY-rect.top)*(cv.height/rect.height);let found=null;for(const hit of HEX_HIT){if(Math.hypot(sx-hit.cx,sy-hit.cy)<hit.r){found=hexCells[hit.i];break;}}if(!found){hexTip.style.display='none';return;}hexTip.style.display='block';hexTip.style.left=(ev.clientX+12)+'px';hexTip.style.top=(ev.clientY+12)+'px';const bits=[`TIC ${found.tic}`,found.state];if(found.sde!=null)bits.push(`SDE ${Number(found.sde).toFixed(1)}`);hexTip.textContent=bits.join(' · ');});
$('hexc').addEventListener('mouseleave',()=>hexTip.style.display='none');
$('hexc').addEventListener('click',()=>{const h=hexCells.find(c=>c.tic===hexSel)||hexCells[0];if(h)pickHexStar(h.tic);});
$('rp_play').onclick=()=>{hexPlaying=!hexPlaying;$('rp_play').textContent=hexPlaying?'⏸ Pause':'▶ Play';if(hexPlaying){if(hexIdx>=hexReplay.length-1)hexIdx=0;clearInterval(hexTimer);hexTimer=setInterval(()=>{hexIdx=Math.min(hexReplay.length-1,hexIdx+1);$('rp_scrub').value=String(hexIdx);$('rp_lbl').textContent=`${hexIdx} / ${hexReplay.length}`;drawHex(hexMask());if(hexIdx>=hexReplay.length-1){hexPlaying=false;$('rp_play').textContent='▶ Play';clearInterval(hexTimer);}},Math.max(40,400/hexSpeed));}else clearInterval(hexTimer);};
document.querySelectorAll('[data-sp]').forEach(b=>b.onclick=()=>{document.querySelectorAll('[data-sp]').forEach(x=>x.classList.remove('on'));b.classList.add('on');hexSpeed=+b.dataset.sp||1;});
$('rp_scrub').oninput=()=>{hexIdx=+ $('rp_scrub').value||0;$('rp_lbl').textContent=`${hexIdx} / ${hexReplay.length}`;drawHex(hexMask());};
"""

POLL_JS = r"""
// ===== worker polling (no SSE) =====
const PAGE_VERSION='__APP_VERSION__';
const POLL_MS=250,FEED_MS=1200,LOG_MS=2200;
let pollBusy=false,feedBusy=false,reloading=false,logAt=0,feedAt=0,lastSky='';
function schedulePoll(){window.clearTimeout(window.__pollTimer);window.__pollTimer=window.setTimeout(poll,POLL_MS);}
async function poll(){if(pollBusy)return;pollBusy=true;try{const res=await fetch('/api/status',{cache:'no-store'});if(!res.ok)return;const data=await res.json();if(data.app_version&&data.app_version!==PAGE_VERSION&&!reloading){reloading=true;location.reload();return;}paintPause(data.resources&&data.resources.pause);const sec=data.batch&&data.batch.sector;if(sec!=null&&sec!==hexSector){hexSector=sec;hexUnit=data.batch.unit_id;loadHexView();fetchSky(sec,data.sky_rev||lastSky);}else if(hexUnit==null&&data.batch) {hexSector=data.batch.sector;hexUnit=data.batch.unit_id;loadHexView();}}finally{pollBusy=false;schedulePoll();}if(Date.now()-feedAt>FEED_MS&&!feedBusy)pollFeed();if(Date.now()-logAt>LOG_MS)pollLog();}
async function pollFeed(){feedBusy=true;feedAt=Date.now();try{const res=await fetch('/api/mission',{cache:'no-store'});if(!res.ok)return;const m=await res.json();if(m.mode){const pref=localStorage.mode||m.mode.mode||'live';applyPaceMode(pref);}if(m.state)onState(m.state);if(m.lc)onLC(m.lc);else if(m.state&&m.state.display&&m.state.display.tic&&!hexSel)pickHexStar(m.state.display.tic);if(m.cands)onCands(m.cands);if(m.hist){HIST=m.hist;drawHist();}const sec=m.state&&m.state.sector;if(sec&&m.sky_rev!==lastSky)fetchSky(sec,m.sky_rev);}finally{feedBusy=false;}}
async function pollLog(){try{const res=await fetch('/api/log',{cache:'no-store'});if(!res.ok)return;const j=await res.json();const lines=(j.lines||[]).map(t=>({t:'',src:'worker',lvl:'info',msg:String(t)}));if(lines.length)onLog(missionFmt(lines));logAt=Date.now();}catch(e){}}
function missionFmt(rows){return rows;}
async function fetchSky(sec,rev){lastSky=rev||lastSky;try{const res=await fetch(`/api/sky?sector=${sec}`,{cache:'no-store'});if(res.ok){const j=await res.json();SKY=j.points||[];}}catch(e){}}
function paintPause(pause){const sw=$('run-switch');if(!sw)return;const st=(pause&&pause.state)||'running';const on=st==='running';sw.setAttribute('aria-checked',on?'true':'false');sw.dataset.state=st;sw.textContent=st==='pausing'?'Pausing…':st==='paused'?'Run · off':'Run · on';sw.classList.toggle('on',on);}
$('run-switch').onclick=async()=>{const paused=$('run-switch').getAttribute('aria-checked')==='true';try{await fetch('/api/pause',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paused}),cache:'no-store'});}catch(e){}poll();};
const PACE_UI={eco:{fast:2,plot:6},live:{fast:.5,plot:2},turbo:{fast:.25,plot:1}};
function applyPaceMode(mode){const p=PACE_UI[mode]||PACE_UI.live;FAST=p.fast;PLOT=p.plot;MODE=mode||'live';document.querySelectorAll('#speed .btn').forEach(b=>b.classList.toggle('on',b.dataset.m===MODE));}
function bindSpeedButtons(){document.querySelectorAll('#speed .btn').forEach(b=>{b.onclick=async()=>{const mode=b.dataset.m||'live';applyPaceMode(mode);localStorage.mode=mode;try{await fetch('/api/mode',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({mode}),cache:'no-store'});}catch(e){}pollFeed();};});}
"""


def main() -> None:
    html = OLD.read_text(encoding="utf-8")
    layout = LAYOUT.read_text(encoding="utf-8")
    mock = MOCK.read_text(encoding="utf-8")
    mock = re.sub(r"\.mockbar\{[^}]+\}", "", mock)
    mock = re.sub(r"\.sample\{[^}]+\}", "", mock)
    hex_html = HEX.read_text(encoding="utf-8")
    hex_html = re.sub(r"<span class=\"sample\">[^<]*</span>", "", hex_html)
    hex_html = re.sub(r"TIC 229401727", "–", hex_html)
    hex_html = re.sub(r'class="tag new" id="sel_tag">passes threshold', 'class="tag" id="sel_tag">–', hex_html)
    hex_html = re.sub(r"<span class=\"sample\">sample render</span>", "", hex_html)

    # Head: version, icon path, title
    html = html.replace(
        '<link rel="icon" type="image/svg+xml" href="/img/favicon.svg">',
        '<meta name="rhexas-version" content="__APP_VERSION__">\n'
        '<meta http-equiv="Cache-Control" content="no-store">\n'
        '<link rel="icon" type="image/svg+xml" href="/img/triskelion.svg?v=__APP_VERSION__">',
        1,
    )
    html = html.replace(
        "<title>Mega Rhexas · Live Transit Search</title>",
        "<title>Mega Rhexas</title>",
        1,
    )
    html = html.replace(
        ".vc canvas{width:100%}</style>",
        ".vc canvas{width:100%}\n"
        + layout
        + "\n"
        + mock
        + "nav.tabs{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0 0}nav.tabs a{color:var(--tx);text-decoration:none;border:1px solid var(--bd);border-radius:999px;padding:6px 12px;font-size:12px;font-weight:600}nav.tabs a[aria-current=\"page\"]{border-color:var(--c1);background:#7c5cff22}nav.tabs em{font-style:normal;color:var(--gold);margin-left:6px}#run-switch{cursor:pointer}</style>",
        1,
    )

    # Header: nav + run switch + unit hint
    nav = (
        '<nav class="tabs" aria-label="Pages">'
        '<a href="/?v=__APP_VERSION__" aria-current="page">Status</a>'
        '<a href="/sectors?v=__APP_VERSION__">Sectors</a>'
        '<a href="/batches?v=__APP_VERSION__">Batches</a>'
        '<a href="/discoveries?v=__APP_VERSION__">Discoveries</a>'
        '<a href="/candidates?v=__APP_VERSION__">Candidates <em id="tab-candidates"></em></a>'
        '<a href="/vetting?v=__APP_VERSION__">Vetting</a>'
        '<a href="/review?v=__APP_VERSION__">Review</a>'
        '</nav>'
        '<p class="hint" style="margin:6px 0 0">Candidates are unverified until the coordinator checks an upload. This page does not announce a discovery.</p>'
    )
    html = html.replace(
        '<div class="pill tools" id="speed"',
        '<button type="button" class="pill on" id="run-switch" role="switch" aria-checked="true">Run · on</button>'
        '<div class="pill tools" id="speed"',
        1,
    )
    html = html.replace("</header>", "</header>\n" + nav, 1)

    # Card ids and hex row insertion
    html = html.replace(
        '<section class="card s12"><h2>Now processing',
        '<section class="card s12" id="nowcard"><h2>Now processing',
        1,
    )
    html = html.replace(
        '</div></section><section class="card s3"><h2>Signal strength distribution',
        '</div></section>' + hex_html + '<section class="card s3" id="sigcard"><h2>Signal strength distribution',
        1,
    )
    html = html.replace(
        '<section class="card s12"><h2>Console',
        '<section class="card s12" id="concard"><h2>Console',
        1,
    )

    # Unavailable vetting panels
    html = re.sub(
        r'<section class="card s3 vc"><h2>Odd vs even transits.*?</section>',
        f'<section class="card s3 vc" id="oecard"><h2>Odd vs even transits <span class="r sig" id="vc_oe_s"></span></h2>{NA_OE}</section>',
        html,
        count=1,
        flags=re.DOTALL,
    )
    html = re.sub(
        r'<section class="card s3 vc"><h2>Secondary eclipse.*?</section>',
        f'<section class="card s3 vc" id="seccard"><h2>Secondary eclipse (phase 0.5) <span class="r sig" id="vc_sec_s"></span></h2>{NA_SEC}</section>',
        html,
        count=1,
        flags=re.DOTALL,
    )
    html = re.sub(
        r'<section class="card s3 vc"><h2>Centroid shift vs phase.*?</section>',
        f'<section class="card s3 vc" id="cencard"><h2>Centroid shift vs phase <span class="r sig" id="vc_cen_s"></span></h2>{NA_CEN}</section>',
        html,
        count=1,
        flags=re.DOTALL,
    )
    html = html.replace(
        '<div><div class="kv" id="cut_lbl">Sky survey (DSS2, 6′)</div><canvas id="cutc" height="200"></canvas></div>',
        f'<div><div class="kv" id="cut_lbl">Sky survey (DSS2, 6′)</div>{NA_DSS}</div>',
        1,
    )

    # Worker copy tweaks
    html = html.replace(
        "Recoveries of known planets show up here. They prove the search works.",
        "Known TOI and planet recoveries from the search appear here.",
        1,
    )
    html = html.replace(
        "No candidates yet. They appear here, ranked by score, as soon as a star passes vetting.",
        "No candidates yet. Unverified hits appear here ranked by score.",
        1,
    )
    html = html.replace(
        "No new candidates yet. They appear here, ranked by score, as soon as a star passes vetting.",
        "No new candidates yet. Unverified hits appear here ranked by score.",
        1,
    )

    html = html.replace(
        "tg.textContent=vd?vd:(d.passed?'passes vetting':d.status)",
        "tg.textContent=vd?vd:(d.label||d.status||(d.passed?'unverified hit':'below threshold'))",
        1,
    )

    # onState worker fields
    html = html.replace(
        "$('pipe').textContent=s.demo?'demo mode (smoke-test data)':s.pipeline_alive?`pipeline running (pid ${s.pid})`:s.stage=='Done'?'pipeline finished':'pipeline process not detected';",
        "$('pipe').textContent=s.coord_line||(s.demo?'demo mode':s.pipeline_alive?`worker pid ${s.pid}`:'worker not detected');",
        1,
    )
    html = html.replace(
        "$('banner').textContent=(!s.demo&&!s.pipeline_alive&&s.stage!='Done')?'⚠ The pipeline process is not running. If the PC restarted, run rhexas rerun for this sector (downloaded light curves are kept).':'';",
        "$('banner').textContent=s.banner||((!s.demo&&!s.pipeline_alive&&s.stage!='Done')?'⚠ Worker process not detected on this cache.':'');",
        1,
    )
    html = html.replace(
        "{const t=document.querySelector('.trisk');if(t)t.classList.toggle('spin',/search|download/i.test(s.stage||''))}",
        "{const t=document.querySelector('.trisk');if(t)t.classList.toggle('spin',/search|download/i.test(s.stage||'')||s.user_paused===false&&(s.stage==='Downloading'||s.stage==='Searching'))}",
        1,
    )
    html = html.replace(
        "${c.prelim?'<div class=\"kv\" style=\"margin-top:6px\">preliminary · final vetting runs after the search</div>':''}`",
        "${c.prelim?'<div class=\"kv\" style=\"margin-top:6px\">unverified · coordinator has not checked the upload</div>':''}`",
        1,
    )

    # Remove cut/pix movie intervals for missing cutout; keep aperture draw
    html = re.sub(
        r"function drawCutPanel\(\)\{[^}]+\}[^}]+\}[^}]+\}\nsetInterval\(\(\)=>\{drawPix\(\);\},140\);setInterval\(drawCutPanel,1000\);",
        "setInterval(()=>{drawPix();},140);",
        html,
        count=1,
    )
    html = html.replace("$('pix_note').textContent=", "$('pix_note').textContent=")
    html = html.replace(
        "'Pixel movies need the star\\'s target-pixel file (downloaded for vetted candidates). Showing the pipeline aperture.'",
        "'Pixel movies are not stored on the worker. Showing the pipeline aperture only.'",
        1,
    )

    # Simpler modal when detail lacks series
    html = html.replace(
        "B.innerHTML=`<span class=\"close\" onclick=\"closeM()\">✕</span><h2>TIC ${tic}</h2><div class=\"empty\">Computing light curve, periodogram and vetting views… (first open of a star takes a few seconds)</div>`;",
        "B.innerHTML=`<span class=\"close\" onclick=\"closeM()\">✕</span><h2>TIC ${tic}</h2><div class=\"empty\">Loading star from cache…</div>`;",
        1,
    )

    # Drop animated vetting charts on dashboard (detail modal may still show LC)
    html = re.sub(r"/\* v3\.1 vetting charts \*/.*?setInterval\(vcDraw,80\);", "", html, flags=re.DOTALL)

    # Replace SSE block
    html = re.sub(
        r"// SSE\nfetch\('/api/sectors'\).*?connect\(\);\n",
        "// sectors + worker tabs\n"
        "fetch('/api/sectors').then(r=>r.json()).then(j=>{const se=$('sector');"
        "se.innerHTML=j.list.map(o=>`<option value=\"${o.port}\" ${o.sector==j.current?'selected':''} "
        "style=\"background:#0b0d1c\">Sector ${o.sector}${o.label?' · '+o.label:''}</option>`).join('');"
        "se.onchange=()=>{location.href=`${location.protocol}//${location.hostname}:${se.value}/`}}).catch(()=>{});\n"
        "let MODE=localStorage.mode||'live';\n"
        + POLL_JS
        + "\n",
        html,
        count=1,
        flags=re.DOTALL,
    )

    # Remove vetFetch calls
    html = html.replace("vetFetch(d.tic);", "")
    html = html.replace("async function openDetail", "async function openDetail")

    html = html.replace(
        "let PLOT=2,ANIM=0;",
        "let PLOT=2,ANIM=0;\nbindSpeedButtons();\nif(localStorage.mode)applyPaceMode(localStorage.mode);\npoll();schedulePoll();",
        1,
    )

    # Inject hex JS before closing script
    html = html.replace("setInterval(drawHist,70);</script>", HEX_JS + "\nsetInterval(drawHist,70);</script>", 1)

    # Update sigma headers when LC loads
    html = html.replace(
        "function onLC(d){LC=d;",
        "function onLC(d){LC=d;if(d.odd_even_sigma!=null)$('vc_oe_s').textContent=Math.abs(+d.odd_even_sigma).toFixed(2)+'σ';"
        "if(d.sec_sigma!=null)$('vc_sec_s').textContent=Math.abs(+d.sec_sigma).toFixed(2)+'σ';",
        1,
    )

    # candidate tab count from status
    html = html.replace(
        "function onPnew(s){",
        "function onPnew(s){const cs=s.new_counts||{};const el=$('tab-candidates');if(el)el.textContent=cs.total?String(cs.total):'';",
        1,
    )

    html = html.replace(
        "fetch('/api/detail?tic='+tic)",
        "fetch('/api/star?tic='+tic)",
        1,
    )

    html = re.sub(
        r"\ndocument\.querySelectorAll\('#speed \.btn'\)\.forEach\(b=>b\.onclick=.*?connect\(\)\);\n",
        "\n",
        html,
    )
    html = re.sub(
        r"<div class=\"kv\" id=\"sel_note\"[^>]*>.*?</div>",
        "",
        html,
        flags=re.DOTALL,
    )

    OUT.write_text(html, encoding="utf-8")
    print(f"Wrote {OUT} ({OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()