<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data:; frame-src 'self' data:; connect-src 'none'; base-uri 'none'; form-action 'none'">
<title>TCD · Карта интерфейса</title>
<style>
*{box-sizing:border-box}
:root{font:14px/1.45 system-ui,sans-serif;color:#e4ebf2;color-scheme:dark;background:#101722}
body{margin:0;overflow:hidden}
header{position:fixed;z-index:4;inset:0 0 auto;display:flex;align-items:center;gap:14px;padding:10px 16px;background:#121b28;border-bottom:1px solid #304356;flex-wrap:wrap}
header strong{font-size:16px;white-space:nowrap}
#version,#count,#match{color:#9eafc0;font-size:12px}
#search{width:min(32vw,340px);min-width:130px}
.tools{margin-left:auto;display:flex;gap:5px;align-items:center}
button,input{font:inherit;border:1px solid #34485c;border-radius:7px;background:#192737;color:inherit;padding:5px 9px}
button{cursor:pointer}
button:hover,button:focus-visible,input:focus-visible{border-color:#94dcf5}
#viewport{position:fixed;inset:0;overflow:hidden;cursor:grab;touch-action:none;background-color:#101722;background-image:radial-gradient(#304152 1px,transparent 1px);background-size:21px 21px}
#viewport.dragging,#viewport.dragging *{cursor:grabbing;user-select:none;-webkit-user-select:none}
#board{position:absolute;left:0;top:0;transform-origin:0 0;padding:30px 140px 50px 46px;width:max-content}
.band{position:relative;width:max-content;padding:16px 24px 26px;border:1px solid #34485b;border-radius:19px;margin-bottom:24px;background:#142030}
.band h2{margin:0;font-size:23px;font-weight:650;color:#e5f4ff}
.band h2 small{font-size:13px;font-weight:500;color:#a6b8c9;margin-left:10px}
.cards{display:grid;grid-auto-flow:column;grid-auto-columns:352px;gap:34px;padding-top:var(--route-space,102px);align-items:start}
.node{position:relative;min-width:0;border:1px solid #34495c;border-radius:12px;background:#192838;padding:13px;box-shadow:0 6px 16px #0a101845}
.node.match{outline:3px solid #f5ce82;outline-offset:4px}
.node h3{font-size:17px;line-height:1.2;margin:0 0 7px}
.meta{color:#b0c1d1;line-height:1.35;margin:7px 0 10px;font-size:12px}
.origin{margin:7px 0 0;color:#9eafc0;font-size:11px}
.id{font:12px ui-monospace,monospace;color:#9ad9ef;max-width:100%}
.chat{border-radius:13px 13px 13px 4px;overflow:hidden;background:#22364b;white-space:pre-wrap;overflow-wrap:anywhere}
.chat img{display:block;width:100%;aspect-ratio:16/9;object-fit:cover}
.chat .text{padding:11px 12px;line-height:1.49}
.chat code{font:13px ui-monospace,monospace;color:#a6d4fc}
.chat .link{color:#91d1ff;text-decoration:underline}
.rows{display:grid;gap:3px;margin-top:4px}
.row{display:flex;gap:3px}
.key{flex:1;text-align:center;background:#253a50;border-radius:5px;padding:6px 5px;min-width:0;overflow-wrap:anywhere;color:#e3f2ff}
iframe{display:block;width:100%;height:690px;background:#0e0e10;border:0;border-radius:9px;pointer-events:none}
.poster{background:#192329;aspect-ratio:16/9;display:grid;place-items:center;font-size:30px;color:#b6d9fa}
#wires{position:absolute;inset:0;pointer-events:none;overflow:visible;z-index:1}
#wires path{fill:none;stroke:#80bdd9;stroke-width:1.4;opacity:.8}
#wires text{fill:#bfeafe;font-size:11px;paint-order:stroke;stroke:#142030;stroke-width:4px;stroke-linejoin:round}
#map{position:fixed;right:14px;bottom:14px;z-index:3;width:165px;height:108px;border:1px solid #4b657a;border-radius:9px;background:#121b28;cursor:pointer}
#toast{position:fixed;z-index:5;bottom:14px;left:14px;color:#f5ce82;background:#192838;border-radius:6px;padding:4px 8px}
#toast:empty{display:none}
@media(max-width:700px){header{gap:7px;padding:7px 9px}#count{display:none}#map{width:104px;height:77px}}
@media(prefers-reduced-motion:reduce){#board{transition:none!important}}
</style>
</head>
<body>
<header>
<strong>TCD · Карта интерфейса</strong><span id="version"></span><span id="count"></span>
<input id="search" type="search" placeholder="Найти карточку" aria-label="Поиск по названию, тексту или ID">
<span id="match" aria-live="polite"></span>
<div class="tools"><button id="minus" aria-label="Уменьшить">−</button><button id="plus" aria-label="Увеличить">+</button><button id="reset">100%</button><button id="fit">Весь холст</button><button id="links" aria-pressed="true">Связи</button></div>
</header>
<main id="viewport" aria-label="Холст"><div id="board"><svg id="wires" aria-hidden="true"></svg></div></main>
<canvas id="map" width="330" height="216" aria-label="Мини-карта"></canvas><output id="toast" aria-live="polite"></output>
<script id="data" type="application/json">__ATLAS_DATA__</script>
<script>
'use strict';
const $ = id => document.getElementById(id);
const data = JSON.parse($('data').textContent);
const viewport = $('viewport'), board = $('board'), bar = document.querySelector('header');
const node = (tag, cls, value) => {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (value !== undefined) el.textContent = value;
  return el;
};
$('version').textContent = data.version;
$('count').textContent = data.counts.cards + ' карточек · ' + data.counts.groups + ' групп';
const entries = new Map(), bands = new Map();
let toastTimer;
async function copy(id) {
  try {
    if (!navigator.clipboard) throw new Error();
    await navigator.clipboard.writeText(id);
    $('toast').textContent = 'Скопировано: ' + id;
  } catch {
    const el = node('input');
    el.value = id;
    $('toast').replaceChildren(el);
    el.select();
    if (document.execCommand('copy')) $('toast').textContent = 'Скопировано: ' + id;
    else return;
  }
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $('toast').textContent = ''; }, 1700);
}
for (const group of data.groups) {
  const section = node('section','band'), heading = node('h2',null,group.name), cards = node('div','cards');
  const records = data.cards.filter(card => card.group === group.id);
  heading.append(node('small',null,String(records.length)));
  section.append(heading,cards);
  board.append(section);
  bands.set(group.id, section);
  for (const card of records) {
    const tile = node('article','node');
    tile.id = card.id;
    const id = node('button','id',card.id);
    id.title = 'Скопировать ID';
    id.addEventListener('click', () => copy(card.id));
    tile.append(node('h3',null,card.name),id,node('p','meta',card.via));
    if (card.frame) {
      const iframe = node('iframe');
      iframe.title = card.name;
      iframe.sandbox = 'allow-scripts';
      iframe.tabIndex = -1;
      iframe.srcdoc = card.frame;
      tile.append(iframe);
    } else {
      const bubble = node('div','chat');
      if (card.image && data.assets[card.image]) {
        const image = node('img');
        image.src = data.assets[card.image];
        image.alt = '';
        bubble.append(image);
      } else if (card.image === 'video') {
        bubble.append(node('div','poster','▶'));
      }
      const text = node('div','text');
      text.innerHTML = card.text; // The generator emits only escaped text and allowlisted tags.
      bubble.append(text);
      tile.append(bubble);
    }
    if (card.buttons.length) {
      const keyboard = node('div','rows');
      for (const buttons of card.buttons) {
        const row = node('div','row');
        for (const text of buttons) row.append(node('span','key',text));
        keyboard.append(row);
      }
      tile.append(keyboard);
    }
    tile.append(node('p','origin',card.source));
    entries.set(card.id,{tile,text:[card.id,card.name,card.via,...card.buttons.flat(),tile.textContent].join(' ').toLowerCase(),group:card.group});
    cards.append(tile);
  }
}
let x = 0, y = 0, scale = 1, targetScale = 1, frame, drag;
const limit = value => Math.max(.1,Math.min(2,value));
const map = $('map'), mapContext = map.getContext('2d');
function drawMap() {
  const k = Math.min((map.width-12)/board.offsetWidth,(map.height-12)/board.offsetHeight);
  mapContext.clearRect(0,0,map.width,map.height);
  mapContext.fillStyle = '#365069';
  for (const {tile} of entries.values()) {
    const box = locationOf(tile);
    mapContext.fillRect(6+box.x*k,6+box.y*k,tile.offsetWidth*k,tile.offsetHeight*k);
  }
  mapContext.strokeStyle = '#a6e7ff';
  mapContext.strokeRect(6-x*k/scale,6+(bar.offsetHeight-y)*k/scale,innerWidth*k/scale,(innerHeight-bar.offsetHeight)*k/scale);
  return k;
}
function paint() { board.style.transform = 'translate('+x+'px,'+y+'px) scale('+scale+')'; drawMap(); }
function stop() { cancelAnimationFrame(frame); targetScale=scale; }
function zoom(to, px, py, animated=true) {
  const tx=(px-x)/scale, ty=(py-y)/scale;
  stop(); targetScale=limit(to);
  function step() {
    const delta=targetScale-scale;
    const done=!animated || Math.abs(delta)<.001;
    scale=done?targetScale:scale+delta*.27;
    x=px-tx*scale; y=py-ty*scale; paint();
    if(!done)frame=requestAnimationFrame(step);
  }
  frame=requestAnimationFrame(step);
}
function fit() {
  stop(); const top=bar.offsetHeight;
  scale=Math.min(1,(innerWidth-24)/board.offsetWidth,(innerHeight-top-20)/board.offsetHeight);
  targetScale=scale; x=(innerWidth-board.offsetWidth*scale)/2; y=top+10; paint();
}
function focus(tile, factor=Math.max(scale,.85)) {
  stop(); scale=factor; targetScale=scale;
  const p=locationOf(tile);
  const band=locationOf(tile.closest('.band'));
  x=Math.min((innerWidth-tile.offsetWidth*scale)/2-p.x*scale,18-band.x*scale);
  y=bar.offsetHeight+25-Math.max(band.y,p.y-145)*scale; paint();
}
function locationOf(tile) {
  let tx=0,ty=0;
  for(let cur=tile;cur&&cur!==board;cur=cur.offsetParent){tx+=cur.offsetLeft;ty+=cur.offsetTop;}
  return {x:tx,y:ty};
}
viewport.addEventListener('pointerdown', e => {
  if(drag || e.button!==0 || e.target.closest('button,input'))return;
  stop(); drag={id:e.pointerId,px:e.clientX,py:e.clientY,dx:e.clientX-x,dy:e.clientY-y,active:false};
});
window.addEventListener('pointermove',e=>{
  if(drag?.id!==e.pointerId)return;
  if(!drag.active){
    if(Math.hypot(e.clientX-drag.px,e.clientY-drag.py)<5)return;
    drag.active=true; viewport.setPointerCapture(e.pointerId);
    viewport.classList.add('dragging'); getSelection()?.removeAllRanges();
  }
  e.preventDefault(); x=e.clientX-drag.dx; y=e.clientY-drag.dy; paint();
});
function endDrag(e){
  if(e.type==='lostpointercapture'&&e.target!==viewport)return;
  if(e.type!=='blur' && drag?.id!==e.pointerId)return;
  drag=null; viewport.classList.remove('dragging');
}
for(const name of ['pointerup','pointercancel','lostpointercapture','blur']) window.addEventListener(name,endDrag);
viewport.addEventListener('selectstart',e=>{if(drag?.active)e.preventDefault();});
viewport.addEventListener('wheel',e=>{
  e.preventDefault();
  if(e.ctrlKey||e.metaKey)zoom(targetScale*Math.exp(-e.deltaY*.004),e.clientX,e.clientY);
  else{stop(); x-=e.shiftKey?e.deltaY:e.deltaX; y-=e.shiftKey?0:e.deltaY; paint();}
},{passive:false});
$('plus').onclick=()=>zoom(targetScale*1.26,innerWidth/2,innerHeight/2);
$('minus').onclick=()=>zoom(targetScale/1.26,innerWidth/2,innerHeight/2);
$('reset').onclick=()=>focus(board.querySelector('.node'),1);
$('fit').onclick=fit;
map.onclick=e=>{
  const r=map.getBoundingClientRect(), k=drawMap();
  stop();
  x=innerWidth/2-((e.clientX-r.left)*map.width/r.width-6)*scale/k;
  y=innerHeight/2-((e.clientY-r.top)*map.height/r.height-6)*scale/k;
  paint();
};
let matches=[], matchIndex=-1;
function showMatch() {
  $('match').textContent=matches.length ? (matchIndex+1)+'/'+matches.length : ($('search').value?'Нет совпадений':'');
  if(matches.length)focus(matches[matchIndex].tile);
}
$('search').addEventListener('input',e=>{
  const query=e.target.value.trim().toLowerCase();
  matches=query?[...entries.values()].filter(v=>v.text.includes(query)):[];
  for(const entry of entries.values())entry.tile.classList.toggle('match',matches.includes(entry));
  matchIndex=matches.length?0:-1;
  showMatch();
});
$('search').addEventListener('keydown',e=>{
  if(e.key!=='Enter'||!matches.length)return;
  matchIndex=(matchIndex+matches.length+(e.shiftKey?-1:1))%matches.length;showMatch();
});
const svg=$('wires');
$('links').onclick=()=>{
  const show=$('links').getAttribute('aria-pressed')!=='true';
  $('links').setAttribute('aria-pressed',String(show));
  svg.style.visibility=show?'visible':'hidden';
};
const usedLanes=new Map();
const nextLane=group=>{
  const lane=(usedLanes.get(group)||0)+1;
  usedLanes.set(group,lane);
  return lane;
};
const routes=data.edges.map(edge=>{
  const from=entries.get(edge.start),to=entries.get(edge.target);
  const cross=from.group!==to.group;
  const lane=nextLane(from.group);
  return {edge,from,to,lane,cross,arrival:cross?nextLane(to.group):lane};
});
for(const [group,band] of bands) {
  band.style.setProperty('--route-space',Math.max(65,28+(usedLanes.get(group)||0)*16)+'px');
}
function S(name,attrs,text) {
  const el=document.createElementNS('http://www.w3.org/2000/svg',name);
  for(const [key,val] of Object.entries(attrs))el.setAttribute(key,val);
  if(text)el.textContent=text;
  return el;
}
function wires() {
  const marker=S('marker',{id:'arrow',markerWidth:8,markerHeight:8,refX:7,refY:4,orient:'auto'});
  marker.append(S('polygon',{points:'0 0, 8 4, 0 8',fill:'#80bdd9'}));
  svg.replaceChildren(marker);
  svg.setAttribute('width',board.offsetWidth);
  svg.setAttribute('height',board.offsetHeight);
  let crossing=0;
  for(const {edge,from,to,lane,cross,arrival} of routes) {
    const a=locationOf(from.tile),b=locationOf(to.tile);
    const ax=a.x+34+(lane%16)*13, bx=b.x+38+(arrival%16)*13;
    const ay=a.y-14-lane*16, by=b.y-14-arrival*16;
    const gutter=board.offsetWidth-135+crossing*3;
    if(cross)crossing++;
    const path=cross ? 'M '+ax+' '+a.y+' V '+ay+' H '+gutter+' V '+by+' H '+bx+' V '+b.y :
      'M '+ax+' '+a.y+' V '+ay+' H '+bx+' V '+b.y;
    svg.append(S('path',{d:path,'marker-end':'url(#arrow)'}),S('text',{x:cross?ax+5:Math.min(ax,bx)+5,y:ay-4},edge.label));
  }
}
new ResizeObserver(()=>{wires();drawMap();}).observe(board);
window.addEventListener('resize',paint);
wires();fit();
window.canvasAtlas={data,entries,fit,view:()=>({x,y,scale})};
</script>
</body>
</html>
