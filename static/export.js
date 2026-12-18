'use strict';
// Выгрузка списка кью: текст для себя, таблица для Excel и промт для ИИ. Использует $, S, walk, detail, label, autoName, isTrack, TL, toast.
let CX={marks:[],text:''},cxMode='list';
const cueName=c=>c.name||autoName(c)||TL[c.type];
const oneLine=(s,n)=>{s=String(s).replace(/\s+/g,' ').trim();return s.length>n?s.slice(0,n)+'…':s};
// строки сценария, на которых висит кью
function places(id){
  const ch=Array.from(CX.text);
  return CX.marks.filter(m=>!m.lost&&m.cue===id).map(m=>{
    let a=m.start,b=m.start;while(a>0&&ch[a-1]!=='\n')a--;while(b<ch.length&&ch[b]!=='\n')b++;
    return oneLine(ch.slice(a,b).join('').replace(/\[\s*#[^\]]*\]|\{\s*(трек|кью)\s*:[^}]*\}/gi,''),60);
  }).filter(Boolean);
}
function cueRows(){
  const out=[];
  walk(S.cues,(c,p,k,d)=>out.push({num:k==='sub'?'⏱ '+(c.at_end?'конец':fmt(c.at)):c.number||'',name:cueName(c),type:TL[c.type],
    info:detail(c,k==='sub'&&isTrack(p.type)),depth:d,places:places(c.id)}));
  return out;
}
const listText=()=>S.name+'\nСписок кью\n\n'+(cueRows().map(r=>{const pad='    '.repeat(r.depth);
  return `${pad}${r.num}. ${r.name} (${r.type})\n${pad}    ${r.info}`+r.places.map(x=>`\n${pad}    в сценарии: «${x}»`).join('')}).join('\n')||'Кью пока нет');
function csvText(){
  // Excel: «;» и BOM; значение, начинающееся с = + - @, иначе посчиталось бы формулой
  const cell=v=>{v=String(v);if(/^[=+\-@\t\r]/.test(v))v="'"+v;return '"'+v.replace(/"/g,'""')+'"'};
  return '\ufeff'+[['Номер','Название','Тип','Параметры','Вложенность','В сценарии'],
    ...cueRows().map(r=>[r.num,r.name,r.type,r.info,r.depth||'',r.places.join(' | ')])].map(r=>r.map(cell).join(';')).join('\r\n');
}
// в метки [#N] годятся только кью основного списка: внутри групп и подслоёв номера повторяются
const promptText=()=>`Ты помогаешь режиссёру мероприятия расставить в сценарии метки запуска кью (музыка, видео, свет) для пульта оператора.

ФОРМАТ МЕТКИ
[#N], где N это номер кью из списка ниже. Например: [#3]
Метка ставится прямо в текст, перед тем словом или действием, на котором оператор должен нажать GO.

СПИСОК КЬЮ (в порядке запуска)
${S.cues.map(c=>`${c.number} — ${cueName(c)} (${TL[c.type]})`).join('\n')}

ПРАВИЛА
1. Не меняй в сценарии ни одного слова, знака и переноса строки. Только вставляй метки. Ошибки и опечатки не исправляй.
2. Используй только номера из списка. Новые кью не придумывай.
3. Расставляй метки в порядке списка: очередь запускается по порядку. Если сценарий требует другого порядка, поставь метку по смыслу и напиши об этом в замечаниях.
4. Если для кью нет подходящего места или ты сомневаешься, не угадывай: не ставь метку и напиши об этом в замечаниях.
5. Где метка уже стоит, оставь её и не ставь вторую.

ЧТО ВЕРНУТЬ
1. Весь сценарий целиком с метками, без сокращений. Если я приложил .docx и ты умеешь возвращать файлы, верни .docx с сохранённым оформлением, добавив в него только метки.
2. Отдельно, после сценария, замечания: таблица «номер кью — после какой фразы поставил — уверен или нет», затем кью без места.

СЦЕНАРИЙ
${CX.text.trim()||'<вставьте текст или приложите файл>'}
`;
function cxShow(mode){
  cxMode=mode;$('#cxarea').value=mode==='prompt'?promptText():listText();$('#cxarea').scrollTop=0;
  document.querySelectorAll('#cx [data-x=list],#cx [data-x=prompt]').forEach(b=>b.classList.toggle('on',b.dataset.x===mode));
}
function download(name,text,type){
  const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([text],{type}));a.download=name;
  document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(a.href),10000);
}
const fileBase=()=>(S.name||'show').replace(/[<>:"/\\|?*\x00-\x1f]/g,'_').slice(0,60);
$('#lib').addEventListener('click',async e=>{
  if(e.target.dataset.l!=='cues'||!S)return;
  try{CX=await(await fetch('/api/script')).json()}catch(x){CX={marks:[],text:''}}
  $('#lib').close();$('#cx').showModal();cxShow('list');
});
$('#cx').onclick=async e=>{
  const a=e.target.dataset.x;if(!a)return;
  if(a==='close')$('#cx').close();
  else if(a==='list'||a==='prompt')cxShow(a);
  else if(a==='copy'){
    const t=$('#cxarea');let ok=true;
    try{await navigator.clipboard.writeText(t.value)}
    catch(x){t.focus();t.select();ok=document.execCommand('copy')}       // с планшета по http буфер доступен только так
    $('#cxmsg').textContent=ok?'Скопировано':'Не получилось: выделите текст и скопируйте вручную';
  }
  else if(a==='txt')download(fileBase()+(cxMode==='prompt'?' промт.txt':' кью.txt'),'\ufeff'+$('#cxarea').value,'text/plain;charset=utf-8');
  else if(a==='csv')download(fileBase()+' кью.csv',csvText(),'text/csv;charset=utf-8');
};
