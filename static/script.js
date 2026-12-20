'use strict';
// Экран сценария. Использует $, S, send, esc, label, walk, findCue, toast, isEdit из index.html.
let SC=null,scrLoading=false,scrView='list',scrKey='',scrLive='',scrPosKey='',pickFor=null,movingId=null,menuMark=null,editShow='';
const CUECOL={audio:'#4aa3df',internal:'#e0a93c',wait:'#63c27d',group:'#9b7be0',midi:'#3fc7b5',vmix:'#e0679f',mtc:'#3fc7b5'};
const narrow=matchMedia('(max-width:700px)');
// list: только список кью; split: список и сценарий рядом; script: только сценарий. На узком экране «рядом» не бывает
const viewNow=()=>scrView==='split'&&narrow.matches?'script':scrView;
const scriptOpen=()=>viewNow()!=='list';
const nextView=()=>({list:narrow.matches?'script':'split',split:'script',script:'list'})[viewNow()];
// Настройки сценария оператора сохраняются в браузере и не меняют текст шоу.
const clampOperatorFont=v=>Math.max(12,Math.min(100,Math.round(+v||18)));
let operatorFont=18,scriptStep='paragraph';
try{
  operatorFont=clampOperatorFont(localStorage.getItem('sc.script.font')||18);
  const savedStep=localStorage.getItem('sc.script.step');
  scriptStep=['paragraph','2','3'].includes(savedStep)?savedStep:'paragraph';
}catch(e){}
function applyScriptSettings(){
  const urlFont=typeof Q!=='undefined'&&Q.get('font')&&/^\d+$/.test(Q.get('font'))?clampOperatorFont(Q.get('font')):null;
  const font=urlFont||operatorFont;
  document.documentElement.style.setProperty('--script-font',font+'px');
  const label=$('#sfont');if(label)label.textContent=font;
  const step=$('#sstep');if(step)step.value=scriptStep;
  fitScriptLines();
  updateScriptCursor();
}
function changeScriptFont(delta){
  if(typeof FIXVIEW!=='undefined'&&FIXVIEW==='script'&&Q.get('font'))return;
  operatorFont=clampOperatorFont(operatorFont+delta);
  try{localStorage.setItem('sc.script.font',operatorFont)}catch(e){}
  applyScriptSettings();
}
// позиции на сервере в символах Юникода, а не в UTF-16: иначе эмодзи в тексте сдвигали бы метки
let CH=[];
const cut=(a,b)=>CH.slice(a,b).join('');
function applyView(){
  const v=viewNow();
  for(const n of ['split','script'])document.body.classList.toggle(n,v===n);
  $('#script').hidden=v==='list';
  $('#scrbtn').textContent={list:'☰ Список кью',split:'◫ Рядом',script:'📜 Сценарий'}[nextView()];
  scrKey=scrPosKey='';scriptSync();applyScriptSettings();
}
function setView(v){if(FIXVIEW)return;scrView=v;try{localStorage.setItem('sc.view',v)}catch(e){}applyView()}
function scriptProgress(){
  const update=(el,id)=>{
    const v=(S.voices||[]).find(x=>x.cue===id&&x.dur>0);
    el.classList.toggle('has-progress',!!v);
    if(v){const pct=Math.max(0,Math.min(100,100*v.pos/v.dur));el.style.setProperty('--progress',pct+'%');el.title=label(findCue(id).c)+': '+fmt(v.pos)+' / '+fmt(v.dur)}
    else el.style.removeProperty('--progress');
  };
  document.querySelectorAll('#stext .chip[data-c]').forEach(el=>{const m=SC.marks.find(x=>x.id===el.dataset.c);if(m)update(el,m.cue)});
  document.querySelectorAll('#squeue .q[data-q]').forEach(el=>{const c=S.cues[+el.dataset.q];if(c)update(el,c.id)});
}
function fitScriptLines(){
  if(FIXVIEW!=='script'||Q.get('fit')!=='1'||!scriptOpen())return;
  const box=$('#sbody'),limit=box.clientHeight-24,base=parseFloat(getComputedStyle($('#stext')).fontSize);
  if(limit<=0||!base)return;
  for(const line of document.querySelectorAll('#stext .ln')){
    line.style.fontSize='';
    if(line.scrollHeight<=limit)continue;
    let lo=8,hi=base;
    for(let i=0;i<10;i++){const mid=(lo+hi)/2;line.style.fontSize=mid+'px';if(line.scrollHeight<=limit)lo=mid;else hi=mid}
    line.style.fontSize=lo+'px';
  }
}
let fitTimer;addEventListener('resize',()=>{clearTimeout(fitTimer);fitTimer=setTimeout(()=>{fitScriptLines();updateScriptCursor()},100)});
if(typeof ResizeObserver!=='undefined')new ResizeObserver(()=>updateScriptCursor()).observe($('#sbody'));
async function scriptSync(){
  if(!S||!scriptOpen())return;
  if((!SC||SC.rev!==S.script.rev)&&!scrLoading){
    scrLoading=true;
    try{SC=await(await fetch('/api/script')).json();CH=Array.from(SC.text)}catch(e){}
    scrLoading=false;
  }
  if(SC){scrRender();scriptProgress()}
}
// --- отрисовка
const liveMarks=()=>SC.marks.filter(m=>!m.lost);
function chipInfo(m){
  if(m.missing)return {txt:m.tag?m.quote+' — нет такой кью':'кью удалена',cls:'bad',col:'#e5645a'};
  const x=findCue(m.cue);if(!x)return {txt:'…',cls:'',col:'#8a97a3'};
  const top=x.k==='top',i=top?S.cues.indexOf(x.c):-1;
  const waiting=top&&autoNextIndices().has(i);
  return {txt:(top?'':'↳ ')+label(x.c),col:CUECOL[x.c.type]||'#8a97a3',cls:[x.c.running?'run':top&&i===S.cursor?'next':top&&i<S.cursor?'done':'',waiting?'auto-next':''].filter(Boolean).join(' ')};   // играющая не приглушается, хоть очередь её и прошла
}
const chipHtml=m=>{const c=chipInfo(m);return `<span class="chip ${c.cls}" data-c="${m.id}" style="--c:${c.col}" data-m="${m.id}" title="${esc(c.txt)}" draggable="${!m.tag&&isEdit()}">${esc(c.txt)}</span>`};
// --- оформление из документа; цвета подстраиваются под тёмный фон
const rgb=c=>[1,3,5].map(i=>parseInt(c.slice(i,i+2),16));
const lum=c=>{const [r,g,b]=rgb(c).map(v=>{v/=255;return v<=.04?v/12.9:((v+.055)/1.055)**2.4});return .2126*r+.7152*g+.0722*b};
const contrast=(a,b)=>{const x=lum(a),y=lum(b);return (Math.max(x,y)+.05)/(Math.min(x,y)+.05)};
function readable(c,bg){                      // тёмный цвет осветляется, пока не станет читаться
  for(let k=0;k<8&&contrast(c,bg)<4.5;k++)c='#'+rgb(c).map(v=>Math.round(v+(255-v)*.25).toString(16).padStart(2,'0')).join('');
  return c;
}
function segStyle(st){
  if(!st)return '';
  const css=[],line=[st.u&&'underline',st.s&&'line-through'].filter(Boolean).join(' ');
  if(st.b)css.push('font-weight:700');if(st.i)css.push('font-style:italic');if(line)css.push('text-decoration:'+line);
  if(st.h)css.push('background:'+st.h,'color:'+(st.c&&contrast(st.c,st.h)>=3?st.c:contrast('#000000',st.h)>contrast('#ffffff',st.h)?'#111111':'#ffffff'));
  else if(st.c)css.push('color:'+readable(st.c,'#14181d'));
  return css.join(';');
}
function paraAttr(p){
  if(!p)return '';
  const css=[];
  if(p.ind)css.push(`padding-left:calc(14px + min(${p.ind}em, 30%))`);
  if(p.first)css.push('text-indent:'+Math.max(p.first,-(p.ind||0))+'em');
  if(p.align)css.push('text-align:'+p.align);
  return css.length?` style="${css.join(';')}"`:'';
}
function textHtml(){
  if(!SC.text)return '<div class="ln det">Сценария пока нет. Переключитесь в «Редактор» и нажмите «✎ Текст сценария».</div>';
  const marks=liveMarks(),out=[],spans=SC.fmt.spans;let start=0,si=0;
  for(const [n,line] of SC.text.split('\n').entries()){
    const len=Array.from(line).length,end=start+len;
    const here=marks.filter(m=>m.start<end&&m.end>start||m.start===start&&len===0);
    const pts=new Set([start,end]);
    for(const m of here){pts.add(Math.max(start,m.start));pts.add(Math.min(end,m.end))}
    while(si<spans.length&&spans[si][1]<=start)si++;
    const fm=[];for(let j=si;j<spans.length&&spans[j][0]<end;j++){fm.push(spans[j]);pts.add(Math.max(start,spans[j][0]));pts.add(Math.min(end,spans[j][1]))}
    const p=[...pts].sort((a,b)=>a-b);let h='';
    for(let k=0;k<p.length-1;k++){
      const a=p[k],b=p[k+1];
      h+=here.filter(m=>m.start===a).map(chipHtml).join('');
      const over=here.filter(m=>m.start<b&&m.end>a);
      if(over.some(m=>m.tag))continue;                  // сама разметка заменена меткой
      const last=over[over.length-1],doc=segStyle(fm.find(s=>s[0]<=a&&s[1]>a)?.[2]);
      const css=(last?`--c:${chipInfo(last).col};`:'')+doc;
      h+=`<span data-o="${a}"${last?' class="hl"':''}${css?` style="${css}"`:''}>${esc(cut(a,b))}</span>`;
    }
    const pp=SC.fmt.paras[n],num=pp&&pp.num?`<span class="lnum">${esc(pp.num)}</span>`:'';
    out.push(`<div class="ln" data-a="${start}" data-b="${end}"${paraAttr(pp)}>${num}${h||(num?'':'<br>')}</div>`);
    start=end+1;
  }
  return out.join('');
}
function scrRender(){
  // текст пересобирается только при правках: во время игры меняются одни классы меток, иначе слетало бы выделение
  const cueSig=[];walk(S.cues,c=>cueSig.push(c.id,label(c)));
  const key=JSON.stringify([SC.rev,cueSig,isEdit()]),running=[];walk(S.cues,c=>c.running&&running.push(c.id));
  const live=JSON.stringify([key,S.cursor,S.script.pos,running]);
  if(key!==scrKey){
    scrKey=key;scrPosKey='';
    $('#stext').innerHTML=textHtml();
    fitScriptLines();
    const lost=SC.marks.filter(m=>m.lost);
    $('#slost').hidden=!lost.length;
    $('#slost').innerHTML=lost.length?`<b>Потерянные метки: ${lost.length}</b> — этих мест в новом тексте нет.`+lost.map(m=>`<div><span><span class="chip" style="--c:${chipInfo(m).col}">${esc(chipInfo(m).txt)}</span> «…${esc(m.before.slice(-25))}<b>${esc(m.quote)}</b>${esc(m.after.slice(0,25))}…»</span><button type="button" data-lm="${m.id}" data-edit>Привязать к выделенному</button><button type="button" data-ld="${m.id}" data-edit>✕</button></div>`).join(''):'';
    scrLive='';
  }
  if(live!==scrLive){
    scrLive=live;
    for(const el of document.querySelectorAll('#stext .chip[data-c]')){
      const m=SC.marks.find(x=>x.id===el.dataset.c);if(m)el.className='chip '+chipInfo(m).cls;
    }
    // следующая кью может стоять в тексте дважды: яркой остаётся только та метка, на которую прыгнет GO
    const nx=[...document.querySelectorAll('#stext .chip.next')],
      at=el=>SC.marks.find(x=>x.id===el.dataset.c).start,go=nx.find(el=>at(el)>=S.script.pos)||nx[nx.length-1];
    for(const el of nx)if(el!==go)el.classList.remove('next');
    for(const ln of document.querySelectorAll('#stext .ln')){
      ln.classList.toggle('playing',!!ln.querySelector('.chip.run'));
      ln.classList.toggle('upcoming',!!ln.querySelector('.chip.next'));
    }
    renderQueue();
  }
  const pk=S.script.pos+':'+S.script.rev;
  if(pk!==scrPosKey){
    scrPosKey=pk;
    document.querySelectorAll('#stext .ln.here').forEach(d=>d.classList.remove('here'));
    const ln=[...document.querySelectorAll('#stext .ln[data-a]')].find(d=>S.script.pos>=+d.dataset.a&&S.script.pos<=+d.dataset.b);
    if(ln){ln.classList.add('here');if(!isEdit()||scrFollow)scrollHere()}
  }
  updateScriptCursor();
}
function updateScriptCursor(){
  const cursor=$('#scursor'),box=$('#sbody'),ln=$('#stext .ln.here');
  if(!ln||!S||!scriptOpen()){cursor.hidden=true;return}
  const rect=scriptPositionRect(S.script.pos),bounds=box.getBoundingClientRect(),lineHeight=parseFloat(getComputedStyle(ln).lineHeight)||rect?.height||0;
  if(!rect||!rect.height||!lineHeight){cursor.hidden=true;return}
  const paragraph=ln.getBoundingClientRect(),stepHeight=scriptStep==='paragraph'?paragraph.height:lineHeight*+scriptStep;
  let top=scriptStep==='paragraph'?paragraph.top:rect.top;
  let height=scriptStep==='paragraph'?paragraph.height:Math.min(stepHeight,paragraph.bottom-top);
  if(scriptStep!=='paragraph')top=Math.max(paragraph.top,Math.min(top,paragraph.bottom-height));
  cursor.hidden=false;
  cursor.style.top=(top-bounds.top+box.scrollTop)+'px';
  cursor.style.height=height+'px';
}
function scriptPositionRect(pos){
  const ln=$('#stext .ln.here');if(!ln)return null;
  const segs=[...ln.querySelectorAll('[data-o]')];
  const seg=segs.find(s=>pos>=+s.dataset.o&&pos<+s.dataset.o+Array.from(s.textContent).length)
    ||[...segs].reverse().find(s=>+s.dataset.o+Array.from(s.textContent).length<=pos);
  if(!seg||!seg.firstChild)return ln.getBoundingClientRect();
  const chars=Array.from(seg.textContent),index=Math.max(0,Math.min(chars.length-1,pos-(+seg.dataset.o)));
  const off=chars.slice(0,index).join('').length;
  const r=document.createRange();r.setStart(seg.firstChild,off);r.setEnd(seg.firstChild,off+chars[index].length);
  return r.getBoundingClientRect();
}
function scrollHere(){
  const ln=$('#stext .ln.here'),box=$('#sbody');if(!ln)return;
  const rect=scriptPositionRect(S.script.pos)||ln.getBoundingClientRect();
  const top=rect.top-box.getBoundingClientRect().top;
  if(FIXVIEW==='script'){
    if(top<0||top+rect.height>box.clientHeight||top>box.clientHeight*.3)box.scrollBy({top:top-8,behavior:'smooth'});
  }else if(top<box.clientHeight*.15||top>box.clientHeight*.6)box.scrollBy({top:top-box.clientHeight*.3,behavior:'smooth'});
}
// Переход по 2 или 3 видимым строкам внутри длинного абзаца; на границе — обычный переход к соседнему абзацу.
function moveScriptLines(dir,step=scriptStep){
  if(step==='paragraph'){send({op:'script_go',line:dir});return}
  const ln=$('#stext .ln.here'),box=$('#sbody'),rect=scriptPositionRect(S.script.pos);
  if(ln&&rect){
    const bounds=box.getBoundingClientRect(),lineHeight=parseFloat(getComputedStyle(ln).lineHeight)||rect.height;
    const y=Math.max(bounds.top+2,Math.min(bounds.bottom-2,rect.top+lineHeight*(dir*+step+.5)));
    const x=Math.max(bounds.left+2,Math.min(bounds.right-2,ln.getBoundingClientRect().left+20));
    let node,off;
    if(document.caretPositionFromPoint){const p=document.caretPositionFromPoint(x,y);if(p){node=p.offsetNode;off=p.offset}}
    else if(document.caretRangeFromPoint){const r=document.caretRangeFromPoint(x,y);if(r){node=r.startContainer;off=r.startOffset}}
    const pos=node?pointOffset(node,off):null;
    if(pos!=null&&pos>=+ln.dataset.a&&pos<=+ln.dataset.b&&(dir>0?pos>S.script.pos:pos<S.script.pos)){
      send({op:'script_go',pos});return;
    }
  }
  send({op:'script_go',line:dir});
}
function renderQueue(){
  const marked=new Set(liveMarks().map(m=>m.cue)),waiting=autoNextIndices(),row=(i,cls,tag)=>{const c=S.cues[i];
    if(waiting.has(i)){cls+=' auto-next';tag='⏳ автопереход'}
    if(c.running){cls+=' running';if(cls.includes('past'))tag='играет'}
    return `<div class="q ${cls}" data-q="${i}"><b>${tag}</b><span>${esc(label(c))}${marked.has(c.id)||!SC.text?'':' <i class="det">(без метки)</i>'}</span></div>`};
  let h='';const n=S.cursor;
  for(let i=Math.max(0,n-2);i<n;i++)h+=row(i,'past','прошло');
  if(n<S.cues.length)h+=row(n,'now','по GO');else h+='<div class="q now"><b>по GO</b><span>— конец списка —</span></div>';
  for(let i=n+1;i<Math.min(S.cues.length,n+4);i++)h+=row(i,i>n+1?'later':'',i===n+1?'дальше':'');
  $('#squeue').innerHTML=h;
}
// --- выделение -> позиции в тексте
function pointOffset(node,off){
  const el=node.nodeType===3?node.parentElement:node;
  if(!el||!$('#stext').contains(el))return null;
  const seg=el.closest('[data-o]');
  if(seg)return +seg.dataset.o+(node.nodeType===3?Array.from(node.data.slice(0,off)).length:off?Array.from(seg.textContent).length:0);
  const ln=el.closest('.ln[data-a]');if(!ln)return null;
  const r=document.createRange();r.setStart(node,off);                 // между кусками (у метки): берём начало следующего куска
  const next=[...ln.querySelectorAll('[data-o]')].find(s=>r.comparePoint(s,0)>=0);
  return next?+next.dataset.o:+ln.dataset.b;
}
function selection(){
  const s=getSelection();if(!s.rangeCount||s.isCollapsed)return null;
  const r=s.getRangeAt(0),a=pointOffset(r.startContainer,r.startOffset),b=pointOffset(r.endContainer,r.endOffset);
  return a==null||b==null||b<=a?null:{start:a,end:b,text:cut(a,b),text_rev:SC.text_rev};
}
const markSend=o=>send({op:'script_mark',...o});
// --- выбор кью для метки
function openPicker(target){
  pickFor=target;$('#scueq').textContent=target.sel?'«'+target.sel.text.trim().slice(0,80)+'»':'';
  $('#scuef').value='';fillPicker();$('#scue').showModal();$('#scuef').focus();
  scrollPickerToNow();
}
// список кью открывается прокрученным к текущей позиции (кью, на которой стоит очередь)
function scrollPickerToNow(){
  const c=S.cues[S.cursor];if(!c)return;
  const b=$('#scuel').querySelector(`[data-cue="${c.id}"]`);if(!b)return;
  b.classList.add('now');b.scrollIntoView({block:'center'});
}
function fillPicker(){
  const q=$('#scuef').value.trim().toLowerCase(),a=[];
  walk(S.cues,(c,p,k,d)=>{const t=label(c);if(!q||(c.number||'').toLowerCase()===q||t.toLowerCase().includes(q))a.push({c,d,t})});
  if(q)a.sort((x,y)=>((y.c.number||'').toLowerCase()===q&&!y.d)-((x.c.number||'').toLowerCase()===q&&!x.d));
  const now=S.cues[S.cursor]&&S.cues[S.cursor].id;
  $('#scuel').innerHTML=a.map(x=>`<button type="button" data-cue="${x.c.id}"${x.c.id===now?' class="now"':''} style="padding-left:${10+x.d*18}px;border-left:4px solid ${CUECOL[x.c.type]}">${esc(x.t)}</button>`).join('')||'<div class="det">Нет такой кью. Кью создаются в списке кью.</div>';
}
function choose(cue){
  $('#scue').close();if(!pickFor)return;
  if(pickFor.id)markSend({do:'cue',id:pickFor.id,cue});
  else markSend({do:'add',cue,start:pickFor.sel.start,end:pickFor.sel.end,text_rev:pickFor.sel.text_rev});
  pickFor=null;getSelection().removeAllRanges();
}
function addFromSelection(){
  if(!isEdit())return toast('Метки ставятся в режиме «Редактор»',true);
  const sel=selection();if(!sel)return toast('Выделите в тексте фразу, на которую повесить кью',true);
  if(movingId){markSend({do:'move',id:movingId,start:sel.start,end:sel.end,text_rev:sel.text_rev});movingId=null;getSelection().removeAllRanges();toast('Метка перенесена');return}
  openPicker({sel});
}
$('#scuef').oninput=fillPicker;
$('#scuef').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();const b=$('#scuel button');if(b)choose(b.dataset.cue)}};
$('#scue').onclick=e=>{const b=e.target.closest('[data-cue]');if(b)choose(b.dataset.cue);else if(e.target.dataset.c)$('#scue').close()};
// --- клики
$('#stext').onclick=e=>{
  if(!SC)return;
  const chip=e.target.closest('.chip');
  if(chip){
    const m=SC.marks.find(x=>x.id===chip.dataset.m);if(!m)return;
    if(!isEdit()){if(!m.missing)send({op:'script_go',mark_id:m.id});return}
    menuMark={...m,text_rev:SC.text_rev};
    $('#smt').textContent=chipInfo(m).txt;$('#smq').textContent=m.tag?'Напечатана в тексте: '+m.quote+'. Чтобы убрать или переставить, измените текст сценария.':'«'+m.quote.slice(0,120)+'»';
    document.querySelectorAll('#smenu [data-inl]').forEach(b=>b.hidden=m.tag);
    $('#smenu').returnValue='';$('#smenu').showModal();return;
  }
  if(isEdit()||String(getSelection()))return;                  // в редакторе щелчки и выделение позицию не двигают
  const ln=e.target.closest('.ln[data-a]');if(!ln)return;
  let node,off;
  if(document.caretPositionFromPoint){const p=document.caretPositionFromPoint(e.clientX,e.clientY);if(p){node=p.offsetNode;off=p.offset}}
  else if(document.caretRangeFromPoint){const r=document.caretRangeFromPoint(e.clientX,e.clientY);if(r){node=r.startContainer;off=r.startOffset}}
  const pos=node?pointOffset(node,off):null;
  send({op:'script_go',pos:pos!=null&&pos>=+ln.dataset.a&&pos<=+ln.dataset.b?pos:+ln.dataset.a});
};
$('#smenu').onclose=()=>{
  const m=menuMark,a=$('#smenu').returnValue;menuMark=null;if(!m)return;
  if(a==='go'&&!m.missing)send({op:'script_go',mark_id:m.id});
  else if(a==='fire'&&!m.missing)send({op:'fire',id:m.cue});
  else if(a==='cue')openPicker({id:m.id});
  else if(a==='delete')markSend({do:'delete',id:m.id});
  else if(a==='move'){movingId=m.id;toast('Выделите новое место и нажмите M (Esc — отмена)',false,6000)}
};
// перетаскивание метки на другое слово
let dragMark=null;
$('#stext').addEventListener('dragstart',e=>{const c=e.target.closest&&e.target.closest('.chip');
  if(!c||!isEdit()){e.preventDefault();return}dragMark=c.dataset.m;e.dataTransfer.setData('text/plain',c.textContent);e.dataTransfer.effectAllowed='move'});
$('#stext').addEventListener('dragend',()=>{dragMark=null});
$('#stext').addEventListener('dragover',e=>{if(dragMark){e.preventDefault();e.dataTransfer.dropEffect='move'}});
$('#stext').addEventListener('drop',e=>{
  if(!dragMark)return;e.preventDefault();const id=dragMark;dragMark=null;
  let node,off;
  if(document.caretPositionFromPoint){const p=document.caretPositionFromPoint(e.clientX,e.clientY);if(p){node=p.offsetNode;off=p.offset}}
  else if(document.caretRangeFromPoint){const r=document.caretRangeFromPoint(e.clientX,e.clientY);if(r){node=r.startContainer;off=r.startOffset}}
  const at=node?pointOffset(node,off):null,m=SC.marks.find(x=>x.id===id);if(at==null||!m)return;
  const word=i=>i>=0&&i<CH.length&&/[\p{L}\p{N}]/u.test(CH[i]);
  let a=at;while(word(a-1))a--;
  let b=a;while(b<CH.length&&CH[b]!=='\n'&&b-a<Math.max(Array.from(m.quote).length,1))b++;
  while(word(b-1)&&word(b))b++;
  if(cut(a,b).trim())markSend({do:'move',id,start:a,end:b,text_rev:SC.text_rev});
});
$('#slost').onclick=e=>{
  const lm=e.target.dataset.lm,ld=e.target.dataset.ld;
  if(lm){movingId=lm;if(selection())addFromSelection();else toast('Выделите новое место и нажмите M (Esc — отмена)',false,6000)}
  else if(ld)markSend({do:'delete',id:ld});
};
$('#sbar').addEventListener('mousedown',e=>{if(!e.target.closest('select,input'))e.preventDefault()});        // кнопки не должны сбрасывать выделение в тексте
$('#slost').addEventListener('mousedown',e=>e.preventDefault());
$('#sbar').onclick=e=>{
  const a=e.target.dataset.s;if(!a)return;
  if(a==='up'||a==='down')moveScriptLines(a==='up'?-1:1);
  else if(a==='font-down')changeScriptFont(-2);
  else if(a==='font-up')changeScriptFont(2);
  else if(a==='prev'||a==='next')send({op:'script_go',mark:a==='prev'?-1:1});
  else if(a==='follow'){scrFollow=!scrFollow;try{localStorage.setItem('sc.follow',scrFollow?'1':'0')}catch(x){}syncFollow();if(scrFollow)scrollHere()}
  else if(a==='here')$('#stext .ln.here')?.scrollIntoView({block:'center',behavior:'smooth'});
  else if(a==='add')addFromSelection();
  else if(a==='text')openText();
};
$('#sstep').onchange=e=>{scriptStep=['paragraph','2','3'].includes(e.target.value)?e.target.value:'paragraph';try{localStorage.setItem('sc.script.step',scriptStep)}catch(x){}};
$('#squeue').onclick=e=>{const q=e.target.closest('[data-q]');if(q)send({op:'select',index:+q.dataset.q})};
// клавиши на экране сценария; true = обработано
function scriptKey(e){
  if(!scriptOpen()||e.ctrlKey||e.metaKey||e.altKey)return false;
  const map={ArrowLeft:-1,ArrowRight:1};      // ↑↓ везде ходят по кью: их обрабатывает index.html
  if(map[e.code]){e.preventDefault();moveScriptLines(map[e.code]);return true}
  if(e.code==='KeyM'){e.preventDefault();addFromSelection();return true}       // e.code: работает и в русской раскладке
  if(e.code==='Delete')return viewNow()==='script';                            // не удалять кью, которых не видно
  if(e.code==='Space'){e.preventDefault();if(!e.repeat)send({op:'go'});return true}
  return false;
}
addEventListener('keydown',e=>{if(e.code==='Escape')movingId=null});
// Ctrl+C / X / V / D в index.html правят список кью: на экране сценария они туда не попадают
addEventListener('keydown',e=>{if(viewNow()==='script'&&(e.ctrlKey||e.metaKey)&&!document.querySelector('dialog[open]')&&['KeyC','KeyX','KeyV','KeyD'].includes(e.code))e.stopImmediatePropagation()},true);
// --- текст сценария: вставить или загрузить файл
let textWas='',ed={base:'',fmt:null,changed:false},pasting=false;
const hasFmt=f=>!!f&&(f.spans.length>0||Object.keys(f.paras).length>0);
function setEd(text,fmt,changed=true){
  ed={base:text,fmt,changed};$('#sfmt').hidden=!hasFmt(fmt);
}
function openText(){
  if(!SC)return;editShow=S.show_id;textWas=SC.text;$('#sarea').value=SC.text;setEd(SC.text,SC.fmt,false);$('#smsg').textContent='';$('#sedit').showModal();$('#sarea').focus();$('#sarea').setSelectionRange(0,0);$('#sarea').scrollTop=0;
}
const dirty=()=>ed.changed||$('#sarea').value!==textWas;
$('#sedit').addEventListener('cancel',e=>{if(dirty()&&!confirm('Закрыть без сохранения?'))e.preventDefault()});
$('#sedit').onclick=async e=>{
  const a=e.target.dataset.e;if(!a)return;
  if(a==='file')$('#sfile').click();
  else if(a==='nofmt')setEd($('#sarea').value,{spans:[],paras:{}});
  else if(a==='cancel'){if(!dirty()||confirm('Закрыть без сохранения?'))$('#sedit').close()}
  else if(a==='save'){
    if(pasting)return;
    try{
      const r=await(await fetch('/api/script',{method:'POST',body:JSON.stringify({text:$('#sarea').value,fmt:ed.fmt,fmt_base:ed.base,show_id:editShow})})).json();
      if(!r.ok){$('#smsg').textContent=r.error;return}
      $('#sedit').close();
      const p=[];if(r.kept)p.push('на месте: '+r.kept);if(r.moved)p.push('переехали: '+r.moved);if(r.lost)p.push('потеряны: '+r.lost);if(r.tags)p.push('из разметки: '+r.tags);
      if(r.unknown.length)p.push('не найдены кью: '+r.unknown.join(', '));
      toast('Сценарий сохранён'+(p.length?'. Метки '+p.join(' · '):''),r.lost>0||r.unknown.length>0,6000);
    }catch(x){$('#smsg').textContent='Нет связи с программой'}
  }
};
$('#sfile').onchange=async e=>{
  const f=e.target.files[0];e.target.value='';if(!f)return;
  if($('#sarea').value.trim()&&!confirm('Заменить текст в редакторе содержимым файла?'))return;
  try{
    const r=await(await fetch('/api/script/file?name='+encodeURIComponent(f.name),{method:'POST',body:f})).json();
    if(r.ok){$('#sarea').value=r.text;setEd(r.text,r.fmt);$('#smsg').textContent=''}else $('#smsg').textContent=r.error;
  }catch(x){$('#smsg').textContent='Не удалось прочитать файл'}
};
// вставка из Google Docs / Word: само поле принимает только буквы, оформление разбирает программа
$('#sarea').addEventListener('paste',async e=>{
  const html=e.clipboardData.getData('text/html'),plain=e.clipboardData.getData('text/plain');
  if(!html)return;
  e.preventDefault();
  const t=e.target,v=t.value,cp=i=>Array.from(v.slice(0,i)).length;
  const req={current:v,base:ed.base,fmt:ed.fmt,start:cp(t.selectionStart),end:cp(t.selectionEnd),html,plain};
  pasting=true;t.readOnly=true;
  try{
    const r=await(await fetch('/api/script/paste',{method:'POST',body:JSON.stringify(req)})).json();
    if(r.ok){
      t.value=r.text;setEd(r.text,r.fmt);$('#smsg').textContent='';
      const c=Array.from(r.text).slice(0,r.caret).join('').length;t.setSelectionRange(c,c);
    }else $('#smsg').textContent=r.error;
  }catch(x){$('#smsg').textContent='Нет связи с программой'}
  pasting=false;t.readOnly=false;
});
$('#scrbtn').onclick=()=>setView(nextView());
narrow.addEventListener('change',applyView);
$('#mode').addEventListener('click',()=>{movingId=null;scrKey='';scriptSync()});
try{scrView=localStorage.getItem('sc.view')||'list'}catch(e){}
if(FIXVIEW)scrView=FIXVIEW;          // ?mode=...: вид задан адресом, кнопка переключения скрыта
let scrFollow=false;try{scrFollow=localStorage.getItem('sc.follow')==='1'}catch(e){}
function syncFollow(){$('#sfollow').classList.toggle('on',scrFollow)}
syncFollow();
applyScriptSettings();
applyView();
