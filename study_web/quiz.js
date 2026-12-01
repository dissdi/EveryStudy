function choiceStorageKey(question){return 'room-choice:'+selected+':'+question.id;}
function chosenOptions(question){
 if(question.status==='answered')return question.submitted_option_ids||[];
 try{const ids=JSON.parse(store.get(choiceStorageKey(question),'[]'));return Array.isArray(ids)?ids.filter(id=>question.options.some(option=>option.id===id)):[];}catch{return [];}
}
function rememberOptions(question,ids){store.set(choiceStorageKey(question),JSON.stringify(ids));}
async function submitOptions(question,ids){
 if(pending.has(selected)||!current?.state.questions?.some(item=>item.id===question.id&&item.status==='open'))return;
 rememberOptions(question,ids);
 const text=ids.map(id=>question.options.find(option=>option.id===id)?.text||'').join(' / ');
 await send('내 답: '+text,'answer','document',question.id,ids);
}
function redrawQuizDraft(){const previous=document.querySelector('.messages')?.scrollTop||0;renderChat({keepScroll:true});requestAnimationFrame(()=>{const messages=document.querySelector('.messages');if(messages)messages.scrollTop=previous;});}
function quizFeedbackRow(label,text,extra=''){
 const row=el('div','',`feedback-row ${extra}`.trim());row.append(el('strong',label),el('p',text));return row;
}
function quizFeedback(question){
 const result=question.result||{},section=el('section','','quiz-feedback '+(question.verdict==='correct'?'is-correct':'needs-review'));
 section.append(el('p',question.verdict==='correct'?'정답입니다. 잘 풀었어요.':question.verdict==='partial'?'순서의 일부가 맞았습니다.':'다시 풀어 볼 문제로 저장했어요.','quiz-result '+(question.verdict==='correct'?'correct':'')));
 if(result.submitted)section.append(el('p',result.submitted,'quiz-submitted'));
 if(result.correct)section.append(quizFeedbackRow('맞은 부분',result.correct));
 if(result.missed&&result.missed!=='없음')section.append(quizFeedbackRow('놓친 부분',result.missed,'missed'));
 if(result.explanation)section.append(quizFeedbackRow('정답과 풀이',result.explanation,'solution'));
 if(question.question_type==='ordering'&&result.correct_order){
  const order=result.correct_order.map(id=>question.options.find(option=>option.id===id)?.text||'').join(' → ');
  section.append(el('p','정답 순서: '+order,'correct-order'));
 }else if(result.option_feedback){
  const details=el('details','','choice-rationales');details.append(el('summary','보기별 해설'));
  for(const option of question.options){
   const correct=result.correct_option_ids?.includes(option.id),picked=question.submitted_option_ids?.includes(option.id);
   const row=el('article','','choice-rationale '+(correct?'is-correct':picked?'is-picked':''));
   const label=correct?'정답 보기':picked?'내가 고른 오답':'다른 오답';
   row.append(el('strong',label+' · '+option.text),el('p',result.option_feedback[option.id]||result.explanation||''));
   details.append(row);
  }
  section.append(details);
 }
 const actions=el('div','','quiz-card-actions');
 const replay=btn('다시 풀기',()=>send('저장한 문제를 다시 풀게 해줘.','replay','document',question.id));
 replay.disabled=pending.has(selected);actions.append(replay);
 const next=btn('새 문제 5개',()=>send('새 문제 다섯 개 내줘.','question',question.scope||'document'),'primary');
 next.disabled=pending.has(selected);actions.append(next);section.append(actions);
 return section;
}
function interactiveQuestion(question){
 const kind=question.question_type||'short_answer';
 if(kind==='short_answer')return null;
 const card=el('section','','interactive-quiz');card.setAttribute('aria-label',questionTypeLabel(kind)+' 문제');
 const active=question.status==='open'&&questionAllowed(question);
 const waiting=pending.has(selected),answered=question.status==='answered';
 const chosen=chosenOptions(question),result=question.result;
 const heading=el('div','','quiz-card-heading');heading.append(el('span','직접 풀어보기','eyebrow'),el('span',questionTypeLabel(kind)+' · '+question.difficulty,'quiz-meta'));card.append(heading);
 card.append(el('h3',question.question,'quiz-question-text'));
 if(question.concept)card.append(el('p',question.concept,'quiz-concept'));
 card.append(el('p',kind==='ordering'?'항목을 순서대로 눌러 답을 만드세요.':kind==='true_false'?'맞다고 생각하는 답을 누르세요.':'가장 알맞은 답을 하나 고르세요.','quiz-instruction'));
 if(kind==='ordering'){
  const track=el('ol','','order-track');track.setAttribute('aria-label','선택한 답의 순서');
  for(let index=0;index<question.options.length;index++){
   const id=chosen[index], option=question.options.find(item=>item.id===id);
   const slot=el('li',option?option.text:(index+1)+'번째 항목을 고르세요',option?'filled':'empty');
   if(option&&answered&&result?.correct_order)slot.className+=result.correct_order[index]===id?' correct-position':' wrong-position';
   track.append(slot);
  }
  card.append(track);
 }
 const choices=el('div','',kind==='true_false'?'quiz-options ox-options':'quiz-options');
 for(const [index,option] of question.options.entries()){
  const picked=chosen.includes(option.id),correct=answered&&result?.correct_option_ids?.includes(option.id),wrong=answered&&kind!=='ordering'&&picked&&!correct;
  const choice=btn('',async()=>{
   if(!active||waiting||pending.has(selected))return;
   if(kind!=='ordering'){await submitOptions(question,[option.id]);return;}
   const next=picked?chosen.filter(id=>id!==option.id):[...chosen,option.id];
   rememberOptions(question,next);
   if(next.length===question.options.length)await submitOptions(question,next);else redrawQuizDraft();
  },'quiz-option'+(picked?' is-selected':'')+(correct?' is-correct':'')+(wrong?' is-wrong':''));
  choice.disabled=!active||waiting;choice.setAttribute('aria-pressed',String(picked));
  choice.setAttribute('aria-label',option.text+(correct?' · 정답':picked?' · 내가 선택함':''));
  choice.append(el('span',kind==='true_false'?'':String.fromCharCode(65+index),'option-letter'),el('span',option.text,'option-text'));
  if(correct)choice.append(el('span','정답','option-mark'));
  else if(picked)choice.append(el('span',kind==='ordering'?(chosen.indexOf(option.id)+1)+'순위':'내 답','option-mark'));
  choices.append(choice);
 }
 card.append(choices);
 const actions=el('div','','quiz-card-actions');
 if(active&&kind==='ordering'){
  for(const [label,update] of [['마지막 선택 취소',()=>chosen.slice(0,-1)],['순서 다시 고르기',()=>[]]]){
   const control=btn(label,()=>{rememberOptions(question,update());redrawQuizDraft();});control.disabled=waiting||!chosen.length;actions.append(control);
  }
  if(chosen.length===question.options.length){const retry=btn('이 순서로 제출',()=>submitOptions(question,chosen),'primary');retry.disabled=waiting;actions.append(retry);}
 }
 if(active){const hint=btn('힌트 보기',()=>send('힌트 줘.','hint','document',question.id));hint.disabled=waiting;actions.append(hint);}
 if(!active&&!answered){
  const replay=btn('다시 풀기',()=>send('저장한 문제를 다시 풀게 해줘.','replay','document',question.id));replay.disabled=waiting;actions.append(replay);
 }
 if(actions.children.length)card.append(actions);
 return card;
}

let sheetCount=5, examSheet=false;

function studyDialog(title){
 const dialog=el('dialog','','workbook');
 const head=el('header'), body=el('div','','workbook-body');
 dialog.setAttribute('aria-label',title);
 head.append(el('h2',title),btn('닫기',()=>dialog.close()));
 dialog.append(head,body);
 dialog.onclose=()=>dialog.remove();
 document.body.append(dialog);
 dialog.showModal();
 return {dialog,body};
}

function configureSheet(settings){
 const {dialog,body}=studyDialog('문제지 만들기');
 const count=select(['1','3','5','10'].map(n=>[n,n+'문항']),String(sheetCount),v=>sheetCount=Number(v),'문항 수');
 const style=select([['practice','연습 · 즉시 채점'],['exam','시험 · 일괄 제출']],examSheet?'exam':'practice',v=>examSheet=v==='exam','풀이 방식');
 const scope=select([['document',studyMode()==='exam'?'시험 범위 전체':'현재 PDF'],['page','현재 쪽']], 'document',()=>{},'출제 범위');
 while(settings.children.length>2)settings.lastElementChild.remove();
 settings.append(field('문항 수',count),field('풀이 방식',style),field('출제 범위',scope));
 const instruction=el('textarea');
 instruction.maxLength=5000;
 instruction.placeholder='예: 이전 문제와 겹치지 않게, 계산과 사례 적용 위주로 내줘.';
 instruction.value=store.get('sheet-instruction:'+selected);
 instruction.oninput=()=>store.set('sheet-instruction:'+selected,instruction.value);
 body.append(settings,field('추가 출제 요청',instruction),btn('문제지 생성',()=>{
   dialog.close();
   send(instruction.value.trim() || scope.selectedOptions[0].textContent+'에서 '+sheetCount+'문제 내줘.','question',scope.value);
 },'primary'));
}

function sheetQuestions(turn){
 return turn.question_ids.map(id=>current.state.questions.find(q=>q.id===id)).filter(Boolean);
}
function sheetLink(turn){
 const qs=sheetQuestions(turn),done=qs.filter(q=>q.status==='answered').length;
 return btn((qs[0]?.exam_sheet?'시험':'연습')+' 문제지 · '+done+'/'+qs.length+' 완료 · '+(done===qs.length?'결과 보기':'이어서 풀기'),()=>openSheet(turn),'sheet-link');
}
function sheetLibrary(){
 const {body}=studyDialog('이 PDF의 문제지');
 const sheets=current.state.history.filter(t=>t.kind==='question_batch').reverse();
 if(!sheets.length)body.append(el('p','이 자료에서 만든 문제지가 없습니다.'));
 for(const turn of sheets)body.append(el('small',turn.created),sheetLink(turn));
}

function openSheet(turn){
 const owner=selected, qs=sheetQuestions(turn);
 if(!qs.length)return;
 const {body,dialog}=studyDialog(qs[0].exam_sheet?'시험 문제지':'연습 문제지');
 const key='worksheet:'+owner+':'+qs[0].id;
 const answers=jsonStore(key+':answers',{});
 let index=Math.max(0,Math.min(qs.length-1,Number(store.get(key+':page','0'))||0)), all=false, busy=false;
 const save=()=>store.set(key+':answers',JSON.stringify(answers));
 const question=i=>current.state.questions.find(q=>q.id===qs[i].id);
 const ready=q=>q.question_type==='short_answer'?Boolean(answers[q.id]?.trim()):answers[q.id]?.length===(q.question_type==='ordering'?q.options.length:1);
 const request=q=>({question_id:q.id,action:'answer',text:q.question_type==='short_answer'?answers[q.id]:'선택한 답 제출',option_ids:q.question_type==='short_answer'?[]:answers[q.id],page:shown.state.page,variant:shown.state.variant,mode:studyMode(),context_document_id:shown.document.id,request_id:crypto.randomUUID()});
 async function submit(q){
   if(busy)return;
   const group=q?[q]:qs.map((_,i)=>question(i));
   if(!group.every(ready)){status.textContent='답을 모두 작성한 뒤 제출해 주세요.';return;}
   busy=true;body.inert=true;status.textContent='채점 중…';
   try{
     const state=await api(root(owner)+(q?'/turn':'/submit-sheet'),q?request(q):group.map(request));
     const session=sessions.get(owner);if(session)session.state=state;
     if(selected===owner){current.state=state;renderChat({keepScroll:true});}
     await loadReviews();
     status.textContent='';
   }catch(e){status.textContent=e.message;}
   finally{busy=false;body.inert=false;if(dialog.open&&selected===owner)draw();}
 }
 const status=el('p','','sheet-status');status.setAttribute('role','status');
 function draw(){
   const completed=qs.filter((q,i)=>question(i).status==='answered').length;
   store.set('room-last-sheet',JSON.stringify({owner,first:qs[0].id,completed,total:qs.length}));
   const nav=el('nav','','sheet-nav');
   qs.forEach((_,i)=>{const q=question(i),b=btn((i+1)+(q.status==='answered'?' ✓':ready(q)?' •':''),()=>{index=i;all=false;store.set(key+':page',String(i));draw();},!all&&index===i?'active':'');nav.append(b);});
   nav.append(btn(all?'한 문항 보기':'전체 보기',()=>{all=!all;draw();}));
   body.replaceChildren(nav,status);
   if(turn.worksheet_request){
     const request=el('details');
     request.append(el('summary','출제 요청 · '+qs.length+'문항'),el('p',turn.worksheet_request));
     body.insertBefore(request,nav);
   }
   for(const i of all?qs.keys():[index]){
     const q=question(i), card=el('section','','sheet-card');
     card.append(el('small',(i+1)+' / '+qs.length+' · '+questionTypeLabel(q.question_type)),el('h3',q.question));
     if(q.status==='answered'){
       const attempt=q.attempts?.at(-1)||{};
       card.append(el('strong',({correct:'정답',incorrect:'다시 풀어보세요',partial:'부분 정답',revealed:'정답 확인'})[q.verdict]||'풀이 결과'),
         el('p','내 답 · '+(attempt.answer||'정답 확인')));
       if(attempt.missed&&attempt.missed!=='없음')card.append(el('p','놓친 부분 · '+attempt.missed));
       card.append(el('p',attempt.explanation||q.result?.explanation||''));
     }
     else if(q.status==='open'){
       if(q.question_type==='short_answer'){
         const input=el('textarea');input.value=answers[q.id]||'';input.placeholder='내 답';input.setAttribute('aria-label','문항 '+(i+1)+' 답');
         input.oninput=()=>{answers[q.id]=input.value;save();};card.append(input);
       }else{
         const chosen=answers[q.id]||[];
         for(const option of q.options){
           const pos=chosen.indexOf(option.id),order=q.question_type==='ordering';
           const b=btn((order&&pos>=0?(pos+1)+'. ':'')+option.text,()=>{
             answers[q.id]=order?(pos<0?[...chosen,option.id]:chosen.filter(id=>id!==option.id)):[option.id];
             save();draw();
           },pos>=0?'active':'');b.setAttribute('aria-pressed',String(pos>=0));card.append(b);
         }
       }
       if(!q.exam_sheet){
         card.append(btn('힌트',async()=>{await send('힌트 줘','hint','document',q.id);const msg=current.state.history.at(-1);if(msg.kind==='hint'&&msg.question_id===q.id)status.textContent=msg.text;}),btn('이 답 제출',()=>submit(q),'primary'));
       }
     }
     card.append(btn(q.review?'복습에 저장됨':q.status==='answered'?'찍어서 맞힘 · 다시 보기':'다시 볼 문제로 저장',async()=>{await toggleReview(q.id,!q.review);draw();}),refs(q.pages,q.citations));
     card.querySelectorAll('.page-link').forEach(a=>a.addEventListener('click',()=>dialog.close()));
     body.append(card);
   }
   if(qs[0].exam_sheet&&qs.some((_,i)=>question(i).status==='open'))body.append(btn('시험 전체 제출',()=>submit(null),'primary'));
 }
 draw();
}

function conceptMap(weakOnly=false,initialMode=studyMode()){
 const {dialog,body}=studyDialog('한눈에 정리');
 dialog.classList.add('overview-window');
 let mode=initialMode,filter=weakOnly,version=0;
 const config=examConfig(),doc=shown.document;
 function renderMap(){
   const token=++version, range=mode==='exam';
   const key='overview:'+ (range?config.document_ids.join(','):doc.id)+':'+shown.state.variant;
   const data=jsonStore(key,null), ratings=jsonStore(key+':ratings',{}), picked=new Set(jsonStore(key+':picked',[]));
   const scope=select([['pdf','현재 PDF'],...(config.valid?[['exam','시험 범위 전체']]:[])],mode,v=>{mode=v;renderMap();},'정리 범위');
   async function generate(){
     const source=range&&!config.document_ids.includes(doc.id)?config.document_ids[0]:doc.id;
     make.disabled=true;message.textContent='자료를 읽고 개념을 정리하고 있습니다…';
     try{await requireWorkbookServer();const result=await api(root()+'/overview',{text:'전체 개념과 흐름 정리',request_id:crypto.randomUUID(),mode,context_document_id:source,page:1,variant:shown.state.variant});
       if(result.concepts?.length)store.set(key,JSON.stringify(result));if(token===version&&dialog.open)renderMap();
     }catch(e){message.textContent=e.message;make.disabled=false;}
   }
   const make=btn(data?'정리 갱신':'개념 정리 만들기',generate),message=el('p');
   const toolbar=el('div','','map-toolbar');
   toolbar.append(scope,make);message.setAttribute('role','status');
   body.replaceChildren(toolbar,message);if(!data)return;
   const clean=text=>String(text).replace(/\s*\[[^\[\]\n]*(?:\.pdf|PDF)[^\[\]\n]*\d+\s*쪽[^\[\]\n]*\]/gi,'').trim();
   const flow=el('details','','map-flow');
   flow.append(el('summary','전체 흐름'));
   for(const line of clean(data.summary).split(/\n+|(?<=다\.)\s+(?=\d+주차)/).filter(Boolean))flow.append(el('p',line));
   body.append(flow);
   async function learn(prompt,action){
     dialog.close();
     if(mode!==studyMode())await changeMode(mode);
     if(mode!==studyMode())return;
     if(range&&!insideExam(shown.document.id))await openSource({document_id:config.document_ids[0],page:1});
     switchMobile('chat');await send(prompt,action);
   }
   const groups=new Map();
   const weekOf=c=>{
     const d=docById(c.citations[0]?.document_id),week=d?.week||'기타';
     const prefix=c.title.match(/^\s*(\d+)주차/);
     return prefix?prefix[1]+'주차':week.replace(/^week0*(\d+)$/i,'$1주차');
   };
   const titleOf=c=>clean(c.title).replace(/^\s*\d+주차\s*[·:–-]\s*/,'');
   for(const c of data.concepts){
     if(filter&&!['헷갈림','잘 모름'].includes(ratings[c.title]))continue;
     const week=weekOf(c);if(!groups.has(week))groups.set(week,[]);
     groups.get(week).push(c);
   }
   const layout=el('div','','map-layout'),nav=el('nav','','map-index'),reader=el('article','','map-reader');
   const toggle=btn(filter?'전체 개념 보기':'약한 개념만 보기',()=>{filter=!filter;renderMap();});
   toggle.setAttribute('aria-pressed',String(filter));nav.append(toggle);
   layout.append(nav,reader);body.append(layout);
   const visible=[...groups.values()].flat();
   const c=visible.find(item=>item.title===store.get(key+':reading'))||visible[0];
   function choose(item){store.set(key+':reading',item.title);renderMap();}
   const mobile=select(visible.map(item=>[item.title,weekOf(item)+' · '+titleOf(item)]),c?.title||'',v=>choose(visible.find(x=>x.title===v)),'읽을 개념');
   mobile.classList.add('map-jump');if(c)nav.append(mobile);
   for(const [week,items] of groups){
     const group=el('section','','map-group');group.append(el('h3',week));
     for(const item of items){
       const button=btn(titleOf(item),()=>choose(item),item===c?'active':'');
       button.setAttribute('aria-current',String(item===c));group.append(button);
     }
     nav.append(group);
   }
   if(!c){reader.append(el('p','아직 헷갈림이나 잘 모름으로 표시한 개념이 없습니다.'));return;}
   reader.append(el('small',weekOf(c)),el('h2',titleOf(c)),el('p',clean(c.brief),'map-brief'));
   for(const line of clean(c.detail).split(/\n+|(?<=[.!?])\s+/).filter(Boolean))reader.append(el('p',line));
   const sources=el('details','','map-sources');sources.append(el('summary','근거 페이지 ('+c.citations.length+')'),refs([],c.citations));
   sources.querySelectorAll('.page-link').forEach(a=>a.addEventListener('click',()=>dialog.close()));reader.append(sources);
   const origin=c.citations.map(r=>(docById(r.document_id)?.title||'PDF')+' '+r.page+'쪽').join(', ');
   const rating=select(['미표시','이해함','헷갈림','잘 모름'].map(v=>[v,v]),ratings[c.title]||'미표시',v=>{
     ratings[c.title]=v;store.set(key+':ratings',JSON.stringify(ratings));
     store.set('room-last-weak',JSON.stringify({owner:doc.id,mode,count:Object.values(ratings).filter(v=>['헷갈림','잘 모름'].includes(v)).length}));
     renderMap();
   },'이해도');
   const attempts=current.state.questions.filter(q=>q.status==='answered'&&q.concept?.includes(c.title)&&q.citations?.some(r=>c.citations.some(k=>r.document_id===k.document_id&&r.page===k.page)));
   const actions=el('div','','map-actions');
   actions.append(field('내 이해도 ',rating),btn('쉽게 설명',()=>learn(origin+'의 '+c.title+'을 예로 설명해줘.','chat')),btn('가리고 설명하기',()=>{
     reader.replaceChildren(el('h2',titleOf(c)));const input=el('textarea');input.placeholder='이 개념을 내 말로 설명해 보세요.';
     reader.append(input,btn('피드백 받기',()=>{if(input.value.trim())learn(origin+'의 '+c.title+'에 대한 내 설명을 평가해줘: '+input.value,'chat');}),btn('다시 읽기',renderMap));input.focus();
   }));
   reader.append(actions);if(attempts.length)reader.append(el('small','최근 풀이 · '+attempts.filter(q=>q.verdict==='correct').length+'/'+attempts.length+' 정답'));
   const mark=btn(picked.has(c.title)?'✓ 집중 학습에 선택됨':'＋ 집중 학습에 담기',()=>{
     if(picked.has(c.title))picked.delete(c.title);else picked.add(c.title);
     store.set(key+':picked',JSON.stringify([...picked]));renderMap();
   });reader.append(mark);
   if(picked.size){
     const tray=el('div','','map-tray');tray.append(el('strong','선택한 개념 '+picked.size+'개'),btn('함께 공부',()=>learn([...picked].join(', ')+'의 관계와 원리를 설명해줘.','chat')),btn('문제지 만들기',()=>learn([...picked].join(', ')+' 개념에서 '+sheetCount+'문제 내줘.','question'),'primary'));body.append(tray);
   }

 }
 renderMap();
}

async function requireWorkbookServer(){
 const response=await fetch('/api/room/workbook-version',{cache:'no-store'});
 if(!response.ok||(await response.json()).version!==4)throw Error('학습실 실행 창을 닫고 start-study-site.bat로 다시 연 뒤 새 창의 주소로 접속해 주세요.');
}
function appendStudyDashboard(work){
 const panel=el('div','','dashboard-actions'),last=jsonStore('room-last-sheet',null);
 panel.append(btn('학습 통계',openLearningStats));
 if(last&&last.completed<last.total&&docById(last.owner))panel.append(btn('풀던 문제지 · '+last.completed+'/'+last.total+' 완료',async()=>{
   await openDocument(last.owner);
   const turn=current?.state.history.find(t=>t.question_ids?.[0]===last.first);
   if(turn)openSheet(turn);
 }));
 if(reviews.length)panel.append(btn('오늘 복습할 문제 '+reviews.length+'개',()=>navigate({view:'review'})));
 const weak=jsonStore('room-last-weak',null);
 if(weak&&docById(weak.owner)&&weak.count)panel.append(btn('다시 볼 개념 '+weak.count+'개',async()=>{
   await openDocument(weak.owner);conceptMap(true,weak.mode);
 }));
 if(panel.children.length)work.append(panel);
}

async function openLearningStats(){
 const {body}=studyDialog('학습 통계');
 body.append(el('p','풀이 기록을 불러오는 중…'));
 try{
   await requireWorkbookServer();
   const records=await api('/api/room/learning-stats');
   let courseFilter='';
   function draw(){
     const rows=records.filter(r=>!courseFilter||docById(r.doc)?.course===courseFilter);
     const counts=new Map();
     for(const row of rows){
       const group=counts.get(row.concept)||{correct:0,partial:0,incorrect:0};
       group[row.verdict]++;
       counts.set(row.concept,group);
     }
     const total=g=>g.correct+g.partial+g.incorrect;
     const groups=[...counts].sort(([,a],[,b])=>a.correct/total(a)-b.correct/total(b)||total(b)-total(a));
     body.replaceChildren(field('과목 ',select([['','전체 과목'],...library.map(c=>[c.id,c.title])],courseFilter,v=>{courseFilter=v;draw();},'통계 과목')));
     if(!rows.length){body.append(el('p','채점한 문제가 생기면 개념별 정답률이 여기에 표시됩니다.'));return;}
     body.append(el('strong','채점한 풀이 '+rows.length+'회 · 정답 '+rows.filter(r=>r.verdict==='correct').length+'회'),el('h3','개념별 정답률 · 낮은 순'));
     for(const [concept,g] of groups){
       const bar=el('progress'), n=total(g);
       bar.max=n;bar.value=g.correct;bar.style.width='100%';bar.style.accentColor='#343434';bar.setAttribute('aria-label',concept+' 정답률');
       const card=el('section','','sheet-card');
       card.append(el('strong',concept+' · '+Math.round(100*g.correct/n)+'%'),bar,el('small','정답 '+g.correct+' · 부분 정답 '+g.partial+' · 오답 '+g.incorrect+' / 총 '+n+'회'));
       body.append(card);
     }
     const history=el('details');history.append(el('summary','푼 문제와 내 답 보기 ('+rows.length+'회)'));
     for(const r of rows){
       const card=el('article','','sheet-card'),doc=docById(r.doc);
       card.append(el('small',[doc?.course_title,doc?.week,doc?.title,r.created].filter(Boolean).join(' · ')),el('strong',r.stem),el('p','내 답 · '+r.submitted),el('small',({correct:'정답',partial:'부분 정답',incorrect:'오답'})[r.verdict]));
       history.append(card);
     }
     body.append(history);
   }
   draw();
 }catch(error){body.replaceChildren(el('p',error.message));}
}

function commandHelp(){
 const {body}=studyDialog('학습 명령어');
 for(const name of ['/문제지 만들기','/통계','/개념정리','/도움말']){
   body.append(btn(name,()=>{
     body.closest('dialog').close();
     const value=name+(name==='/문제지 만들기'?' ':'');
     const input=document.querySelector('.composer textarea');
     if(input){input.value=value;input.dispatchEvent(new Event('input'));input.focus();input.setSelectionRange(value.length,value.length);}
   }));
 }
 body.append(el('small','/문제지 만들기 뒤에 원하는 출제 조건을 적어 보내세요.'));
}

async function openCourseHandout(id,config){
 const title=(course()?.title||id)+' · '+config.start_week+'–'+config.end_week+'주차 학습지';
 const {body,dialog}=studyDialog(title);
 dialog.classList.add('course-handout');
 async function load(){
   const status=el('p','PDF '+config.document_ids.length+'개의 저장된 학습지를 확인하고, 필요한 경우 새로 작성합니다…');
   status.setAttribute('role','status');
   body.replaceChildren(status);
   try{
     const data=await api('/api/room/courses/'+encodeURIComponent(id)+'/handout',{});
     if(!dialog.open)return;
     const print=btn('인쇄 / PDF 저장',()=>window.print());
     body.replaceChildren(print,el('h3','학습 목표'),el('p',data.goal));
     const answers=el('details','','handout-key');answers.append(el('summary','정답과 해설 보기'));
     data.units.forEach((unit,i)=>{
       const section=el('section','','handout-unit');
       section.append(el('small',unit.week+' · '+unit.pdf),el('h2',unit.title),el('strong',unit.key_question));
       for(const paragraph of unit.concepts)section.append(el('p',paragraph));
       const terms=el('dl');
       for(const t of unit.terms)terms.append(el('dt',t.term),el('dd',t.meaning));
       section.append(el('h3','핵심 용어'),terms,el('h3','개념 확인'));
       answers.append(el('h3',unit.title));
       unit.checks.forEach((q,j)=>{
         const number=(i+1)+'-'+(j+1);
         section.append(el('p',number+'. '+q.prompt,'handout-question'));
         answers.append(el('p',number+'. '+q.solution));
       });
       const links=el('div','','references');
       for(const ref of unit.citations){
         const link=el('a',ref.page+'쪽','page-link');
         link.href=routeUrl({view:'document',course:id,week:unit.week,doc:ref.document_id,source:ref.document_id,page:ref.page,variant:'preferred'});
         link.target='_blank';link.rel='noopener';links.append(link);
       }
       section.append(links);body.append(section);
     });
     body.append(answers);
   }catch(error){
     status.textContent=error.message==='Not Found'?'학습실 실행 창을 닫고 start-study-site.bat로 다시 실행해 주세요.':error.message;
     body.append(btn('다시 시도',load));
   }
 }
 await load();
}