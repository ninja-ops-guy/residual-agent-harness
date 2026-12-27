// Real Chromium DOM/storage; synthetic projections, no guest/provider workload.
const {chromium}=require('playwright');
const http=require('node:http'),fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const root=path.resolve(__dirname,'..');
(async()=>{
 const server=http.createServer((req,res)=>{if(req.url==='/'){res.setHeader('Content-Type','text/html');res.end('<!doctype html><title>Retention test</title>');return}const file=path.resolve(root,'.'+req.url.split('?')[0]);if(!file.startsWith(root+path.sep)){res.writeHead(403).end();return}try{res.setHeader('Content-Type','text/javascript');res.end(fs.readFileSync(file))}catch{res.writeHead(404).end()}});
 await new Promise(r=>server.listen(0,'127.0.0.1',r));let browser;
 try{
  browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM_EXECUTABLE_PATH||undefined,args:['--no-sandbox']});
  const page=await browser.newPage();await page.goto(`http://127.0.0.1:${server.address().port}`);
  const result=await page.evaluate(async()=>{
   const {mountMissionControl,storeEvidence,clearLocalConversation}=await import('/demo/vm/mission-control-world.js');
   const id='c-'+'a'.repeat(32),mid='m-'+'b'.repeat(32),ek='residual.chat.evidence.v1.'+id,sk='residual.chat.session.v2.'+id;
   const checks=[];const check=(name,condition)=>{if(!condition)throw Error(name);checks.push(name)};
   const tick=()=>new Promise(r=>setTimeout(r,30));
   const canonical=value=>Array.isArray(value)?`[${value.map(canonical).join(',')}]`:value&&typeof value==='object'?`{${Object.keys(value).sort().map(key=>`${JSON.stringify(key)}:${canonical(value[key])}`).join(',')}}`:JSON.stringify(value);
   const digestText=async text=>{const digest=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(text));return [...new Uint8Array(digest)].map(b=>b.toString(16).padStart(2,'0')).join('')};
   async function ledgerEvent(missionId,seq,kind,data,previous){
    const committed=canonical({data,kind,previous,seq,time_ns:seq+1}),sha256=await digestText(committed);
    const event=committed.replace(',"time_ns":',`,"sha256":"${sha256}","time_ns":`);
    return {frame:JSON.stringify({data:JSON.parse(event),kind:'evidence',mission_id:missionId}),event:JSON.parse(event),sha256};
   }
   async function makeChain(missionId,goal='PRIVATE_MARKER',bundle=null,terminalSeq=1){
    const resultBody={success:true,unresolved:{},values:bundle?{build:bundle}:{}},resultSha256=await digestText(canonical(resultBody));
    const started=await ledgerEvent(missionId,0,'run_started',{goal},'0'.repeat(64));
    const finished=await ledgerEvent(missionId,terminalSeq,'run_finished',{result_sha256:resultSha256,success:true},started.sha256);
    const result=JSON.parse(canonical({...resultBody,trace_root:finished.sha256}));
    return {frame:started.frame,frames:[started.frame,finished.frame],root:finished.sha256,event:started.event,events:[started.event,finished.event],result,resultSha256};
   }
   const chain=await makeChain(mid),frame=chain.frame,root=chain.root;
   const nullFrame=JSON.stringify({data:null,kind:'evidence',mission_id:mid});
   const payload=()=>({mission_id:mid,frames:[...chain.frames],trace_root:root,truncated:false});
   check('persist',storeEvidence(id,payload()));check('exact frame roundtrip',JSON.parse(localStorage.getItem(ek)).frames[0]===frame);
   localStorage.setItem('residual.chat.current.v2',id);localStorage.setItem(sk,JSON.stringify({version:2,id,turns:[],revision:0}));localStorage.setItem('residual.chat.index.v2',JSON.stringify([{id,title:'test'}]));
   let deferHost=false,failNextHost=false,hostRunResolve;
   const mount=()=>{
    const mounted=mountMissionControl({ready:()=>true,focus(){},run(){if(failNextHost)return Promise.reject(Error('synthetic submission failure'));return new Promise(resolve=>{hostRunResolve=resolve})},mailbox(){}});
    // Ordinary runs settle after core's terminal event. Explicit deferHost cases
    // resolve earlier to exercise host/proof ordering without provider workloads.
    const settle=()=>{if(!deferHost)hostRunResolve?.({status:'terminal'})};
    document.querySelector('#mission-control').addEventListener('residual:mission-rejected',settle);
    document.querySelector('#mission-control').addEventListener('residual:mission-verified',settle);
    return mounted;
   };
   let ui=mount();
   check('restoration renders retained content',document.querySelector('#mc-events').textContent.includes('PRIVATE_MARKER'));
   check('separate consent defaults off',!document.querySelector('#mc-remember-evidence').checked);
   document.querySelector('#mc-clear-evidence').click();await tick();
   check('clear removes storage and rendered evidence',!localStorage.getItem(ek)&&document.querySelector('#mc-events').textContent==='');
   check('clear preserves transcript',!!localStorage.getItem(sk));
   check('bounded truncation',storeEvidence(id,{...payload(),frames:[frame,'x'.repeat(300000)]})&&localStorage.getItem(ek).length<=300000&&JSON.parse(localStorage.getItem(ek)).truncated);
   const original=Storage.prototype.setItem;Storage.prototype.setItem=function(){throw Error('quota')};check('quota failure reported',!storeEvidence(id,payload()));check('quota removes stale projection',!localStorage.getItem(ek));Storage.prototype.setItem=original;
   const remove=Storage.prototype.removeItem;Storage.prototype.removeItem=function(){throw Error('denied')};check('deletion failure reported',!clearLocalConversation(id));Storage.prototype.removeItem=remove;
   storeEvidence(id,payload());document.querySelector('#mc-delete-chat').click();check('conversation delete removes both keys',!localStorage.getItem(ek)&&!localStorage.getItem(sk));check('deleted chat absent from history',!localStorage.getItem('residual.chat.index.v2').includes(id));
   check('null outer frame uses canonical exact ordering',nullFrame===`{"data":null,"kind":"evidence","mission_id":"${mid}"}`);
   async function restore(projection,direct=false){
    if(direct)localStorage.setItem(ek,JSON.stringify(projection));else if(!storeEvidence(id,projection))throw Error('test projection was not stored');
    localStorage.setItem('residual.chat.current.v2',id);ui.destroy();ui=mount();await tick();
   }
   const verdict=()=>document.querySelector('#mc-events .mc-ev-chain')?.textContent||'';
   const failed=()=>/could not (?:be )?re-verif/.test(verdict());
   await restore({...payload(),frames:[frame,nullFrame]});
   check('malformed restored event reports failed verification',failed());
   await restore({...payload(),frames:[nullFrame]});
   check('all-malformed null restoration reports failed verification',failed());
   check('all-malformed null restoration has zero renderable events',document.querySelector('#mc-count').textContent==='0');
   const primitiveFrame=JSON.stringify({data:1,kind:'evidence',mission_id:mid});
   await restore({...payload(),frames:[primitiveFrame]});check('primitive restored event reports failed verification',failed()&&document.querySelector('#mc-count').textContent==='0');
   const arrayFrame=JSON.stringify({data:[],kind:'evidence',mission_id:mid});
   await restore({...payload(),frames:[arrayFrame]});check('array restored event reports failed verification',failed()&&document.querySelector('#mc-count').textContent==='0');
   await restore({...payload(),frames:['{"data":']});check('malformed JSON restoration reports failed verification',failed()&&document.querySelector('#mc-count').textContent==='0');
   const skippedFrame=JSON.stringify({data:chain.event,kind:'not_evidence',mission_id:mid});
   await restore({...payload(),frames:[skippedFrame]});check('all-skipped restoration reports failed verification',failed());
   check('all-skipped restoration has zero renderable events',document.querySelector('#mc-count').textContent==='0');
   await restore({...payload(),frames:[]},true);check('empty saved projection reports failed verification',failed()&&verdict().includes('no evidence events'));
   await restore(payload());
   check('valid complete restored chain matches recorded root',verdict().includes('Restored chain re-verified')&&verdict().includes('matches the recorded result root'));
   check('valid complete restored chain remains renderable',document.querySelector('#mc-count').textContent==='2'&&document.querySelector('#mc-events').textContent.includes('PRIVATE_MARKER'));
   const arrayDigestFinished=await ledgerEvent(mid,1,'run_finished',{result_sha256:[chain.resultSha256],success:true},chain.event.sha256);
   await restore({...payload(),frames:[frame,arrayDigestFinished.frame],trace_root:arrayDigestFinished.sha256});
   check('complete restore rejects array-valued terminal result digest',failed()&&verdict().includes('valid result_sha256'));
   await restore({...payload(),trace_root:null});check('complete missing root reports failed verification',failed()&&verdict().includes('valid lowercase trace_root'));
   await restore({...payload(),trace_root:root.toUpperCase()});check('complete uppercase root reports failed verification',failed()&&verdict().includes('valid lowercase trace_root'));
   await restore({...payload(),trace_root:'0'.repeat(64)});check('complete mismatched root reports failed verification',failed()&&verdict().includes('chain head differs'));
   await restore({...payload(),frames:[frame],trace_root:chain.event.sha256});check('complete run_started-only projection rejects missing terminal',failed()&&verdict().includes('missing terminal run_finished'));
   const gapped=await makeChain(mid,'GAPPED SEQUENCE',null,2);await restore({mission_id:mid,frames:gapped.frames,trace_root:gapped.root,truncated:false});
   check('complete projection rejects noncontiguous sequence',failed()&&verdict().includes('noncontiguous sequence'));
   const wrongFirst=await ledgerEvent(mid,0,'run_finished',{result_sha256:'0'.repeat(64),success:true},'0'.repeat(64));
   await restore({mission_id:mid,frames:[wrongFirst.frame],trace_root:wrongFirst.sha256,truncated:false});
   check('complete projection rejects wrong first endpoint',failed()&&verdict().includes('does not start with run_started'));
   await restore({...payload(),frames:[frame],trace_root:null,truncated:true});
   check('valid truncated prefix succeeds without a root',verdict().includes('Restored chain re-verified'));
   check('truncated prefix retains authoritative complete-trace caveat',verdict().includes('projection truncated for storage')&&verdict().includes('guest trace.jsonl holds the complete chain'));

   localStorage.removeItem(ek);
   async function beginMission(prompt){
    await tick();document.querySelector('#mc-mode').value='audit';document.querySelector('#mc-mode').dispatchEvent(new Event('change'));document.querySelector('#mc-prompt').value=prompt;document.querySelector('#mc-form').requestSubmit();await tick();
    const session=JSON.parse(localStorage.getItem(sk));const userTurn=session.turns.filter(turn=>turn.role==='user').at(-1);if(userTurn.text!==prompt)throw Error(`mission submission did not start: ${prompt}`);const missionId=userTurn.mission_id;
    emit({kind:'mission_started',mission_id:missionId,data:{}});return missionId;
   }
   const emit=value=>{const decoded=JSON.stringify(value),encoded=btoa(decoded).replaceAll('+','-').replaceAll('/','_');ui.onOutput('\x1b]777;RESIDUAL;'+encoded+'\x07')};
   const bundleFor=summary=>({summary,files:[{path:'index.html',content:`<h1>${summary}</h1>`}]});
   const completion=(missionId,traceRoot,bundle,boundResult=null)=>({kind:'mission_finished',mission_id:missionId,data:{verification:{result_bound:true,root:traceRoot},result:boundResult||{success:true,trace_root:traceRoot,values:{build:bundle},unresolved:{}},execution:'generated_artifacts',status:'passed',output:`/runs/${missionId}`,source_paths:{}}});
   const noCoreAcceptance=()=>document.querySelector('#mc-result').hidden&&document.querySelector('#mc-artifacts').hidden&&document.querySelector('#mc-preview').hidden&&!document.querySelector('#mc-inline-preview');
   const noWrapperAcceptance=(missionId,marker)=>{
    const saved=JSON.parse(localStorage.getItem(sk));
    return !document.querySelector('#mc-chat').textContent.includes('Artifact bundle ready')&&!document.querySelector('#mc-chat').textContent.includes(marker)&&!saved.turns.some(turn=>turn.text.includes(marker))&&saved.continueFrom!==missionId&&saved.lastBuildMission!==missionId&&saved.lastBundle?.summary!==marker&&!localStorage.getItem(ek);
   };
   let liveMid=await beginMission('Audit the repository');
   const unbound=bundleFor('UNBOUND ACCEPTED BUILD');
   emit({kind:'mission_finished',mission_id:liveMid,data:{verification:{result_bound:true,root:null},result:{success:true,trace_root:null,values:{build:unbound},unresolved:{}},execution:'generated_artifacts',status:'passed',output:'/runs/missing-root',source_paths:{}}});
   check('core rejects missing live trace root',document.querySelector('#mc-result').hidden&&document.querySelector('#mc-run-state').textContent.includes('missing its trace binding'));
   check('engineer wrapper rejects unbound accepted build',!document.querySelector('#mc-chat').textContent.includes('Artifact bundle ready')&&document.querySelector('#mc-chat').textContent.includes('Mission binding rejected'));
   check('world wrapper does not persist unbound accepted build',!localStorage.getItem(sk).includes('UNBOUND ACCEPTED BUILD')&&!localStorage.getItem(sk).includes('"continueFrom":"'+liveMid+'"'));

   document.querySelector('#mc-remember-evidence').checked=true;
   liveMid=await beginMission('Chainless completion must wait');
   const chainless=bundleFor('CHAINLESS ACCEPTED BUILD');emit(completion(liveMid,'0'.repeat(64),chainless));
   check('chainless completion renders no core acceptance while proof is pending',noCoreAcceptance());
   check('chainless completion gives wrappers no acceptance or persistence while pending',noWrapperAcceptance(liveMid,chainless.summary));
   await tick();check('chainless completion gets explicit no-evidence rejection',failed()&&document.querySelector('#mc-run-state').textContent.includes('rejected'));
   check('chainless completion never renders or persists accepted build',noCoreAcceptance()&&noWrapperAcceptance(liveMid,chainless.summary));

   liveMid=await beginMission('Tampered completion must wait');const tampered=bundleFor('TAMPERED ACCEPTED BUILD'),tamperedChain=await makeChain(liveMid,'ORIGINAL EVIDENCE',tampered);
   const tamperedOuter=JSON.parse(tamperedChain.frame);tamperedOuter.data.data.goal='TAMPERED EVIDENCE';
   const tamperedFrame=JSON.stringify({data:tamperedOuter.data,kind:'evidence',mission_id:liveMid});emit(JSON.parse(tamperedFrame));emit(JSON.parse(tamperedChain.frames[1]));
   const subtle=crypto.subtle,originalDigest=subtle.digest;let finishDigest;
   subtle.digest=(...args)=>new Promise((resolve,reject)=>{finishDigest=()=>originalDigest.apply(subtle,args).then(resolve,reject)});
   emit(completion(liveMid,tamperedChain.root,tampered,tamperedChain.result));
   check('tampered completion renders no core acceptance while digest request is pending',noCoreAcceptance());
   check('tampered completion gives wrappers no acceptance or persistence while digest is pending',noWrapperAcceptance(liveMid,tampered.summary));
   finishDigest();subtle.digest=originalDigest;await tick();
   check('tampered completion gets explicit digest-mismatch rejection',failed()&&verdict().includes('digest mismatch'));
   check('tampered completion never renders or persists accepted build',noCoreAcceptance()&&noWrapperAcceptance(liveMid,tampered.summary));

   liveMid=await beginMission('Forged result must match the terminal digest');
   const originalBound=bundleFor('ORIGINAL BOUND RESULT'),forged=bundleFor('FORGED UNBOUND RESULT'),boundChain=await makeChain(liveMid,'BOUND EVIDENCE',originalBound);
   for(const frame of boundChain.frames)emit(JSON.parse(frame));
   const forgedCompletion=completion(liveMid,boundChain.root,forged,boundChain.result);forgedCompletion.data.result.values.build=forged;emit(forgedCompletion);await tick();
   check('forged result gets terminal result-digest rejection',noCoreAcceptance()&&failed()&&verdict().includes('result digest differs from terminal run_finished'));
   check('forged result never renders previews transcript persistence or lineage',noWrapperAcceptance(liveMid,forged.summary)&&!localStorage.getItem(sk).includes(originalBound.summary));

   liveMid=await beginMission('Verifier exception must wait');const exceptional=bundleFor('EXCEPTION ACCEPTED BUILD'),exceptionChain=await makeChain(liveMid,'EXCEPTION EVIDENCE',exceptional);for(const frame of exceptionChain.frames)emit(JSON.parse(frame));
   let failDigest;subtle.digest=()=>new Promise((resolve,reject)=>{failDigest=()=>reject(Error('synthetic verifier failure'))});
   emit(completion(liveMid,exceptionChain.root,exceptional,exceptionChain.result));
   check('exception completion renders no core acceptance while digest request is pending',noCoreAcceptance());
   check('exception completion gives wrappers no acceptance or persistence while digest is pending',noWrapperAcceptance(liveMid,exceptional.summary));
   failDigest();subtle.digest=originalDigest;await tick();
   check('verifier exception gets explicit rejection',failed()&&verdict().includes('browser verifier exception'));
   check('verifier exception never renders or persists accepted build',noCoreAcceptance()&&noWrapperAcceptance(liveMid,exceptional.summary));

   async function lateEvidence(missionId,chain,tamper=false){
    const late=await ledgerEvent(missionId,2,'verification',{status:'pass',message:'LATE VALID FRAME'},chain.root);
    if(!tamper)return late.frame;
    const outer=JSON.parse(late.frame);outer.data.data.message='LATE TAMPERED FRAME';return JSON.stringify(outer);
   }
   for(const tamper of [false,true]){
    liveMid=await beginMission(tamper?'Late tampered evidence must reject':'Late valid evidence must reject');
    const lateBundle=bundleFor(tamper?'LATE TAMPERED ACCEPTED BUILD':'LATE VALID ACCEPTED BUILD'),lateChain=await makeChain(liveMid,'LATE PROOF EVIDENCE',lateBundle),lateFrame=await lateEvidence(liveMid,lateChain,tamper);
    for(const frame of lateChain.frames)emit(JSON.parse(frame));
    subtle.digest=(...args)=>new Promise((resolve,reject)=>{finishDigest=()=>originalDigest.apply(subtle,args).then(resolve,reject)});
    emit(completion(liveMid,lateChain.root,lateBundle,lateChain.result));
    check(`${tamper?'late tampered':'late valid'} completion is pending before the extra frame`,noCoreAcceptance()&&noWrapperAcceptance(liveMid,lateBundle.summary));
    emit(JSON.parse(lateFrame));
    check(`${tamper?'late tampered':'late valid'} frame rejects without joining the verified projection`,failed()&&verdict().includes('after mission_finished')&&document.querySelector('#mc-count').textContent==='2'&&!document.querySelector('#mc-events').textContent.includes(tamper?'LATE TAMPERED FRAME':'LATE VALID FRAME'));
    finishDigest();subtle.digest=originalDigest;await tick();
    check(`${tamper?'late tampered':'late valid'} rejection fences stale asynchronous acceptance`,noCoreAcceptance()&&noWrapperAcceptance(liveMid,lateBundle.summary)&&failed());
   }

   for(const tamper of [false,true]){
    deferHost=true;liveMid=await beginMission(tamper?'Post-settlement late tampered evidence must reject':'Post-settlement late valid evidence must reject');
    const settledBundle=bundleFor(tamper?'POST SETTLEMENT LATE TAMPERED ACCEPTED BUILD':'POST SETTLEMENT LATE VALID ACCEPTED BUILD'),settledChain=await makeChain(liveMid,'POST SETTLEMENT PROOF EVIDENCE',settledBundle),settledLateFrame=await lateEvidence(liveMid,settledChain,tamper);
    for(const frame of settledChain.frames)emit(JSON.parse(frame));
    subtle.digest=(...args)=>new Promise((resolve,reject)=>{finishDigest=()=>originalDigest.apply(subtle,args).then(resolve,reject)});
    emit(completion(liveMid,settledChain.root,settledBundle,settledChain.result));
    hostRunResolve();deferHost=false;await tick();
    check(`${tamper?'post-settlement late tampered':'post-settlement late valid'} host request settles while proof remains pending`,noCoreAcceptance()&&noWrapperAcceptance(liveMid,settledBundle.summary));
    emit(JSON.parse(settledLateFrame));
    check(`${tamper?'post-settlement late tampered':'post-settlement late valid'} frame rejects explicitly without joining the verified projection`,failed()&&verdict().includes('after mission_finished')&&document.querySelector('#mc-count').textContent==='2'&&!document.querySelector('#mc-events').textContent.includes(tamper?'LATE TAMPERED FRAME':'LATE VALID FRAME'));
    finishDigest();subtle.digest=originalDigest;await tick();
    check(`${tamper?'post-settlement late tampered':'post-settlement late valid'} rejection fences all core and world acceptance`,noCoreAcceptance()&&noWrapperAcceptance(liveMid,settledBundle.summary)&&failed());
   }

   deferHost=true;liveMid=await beginMission('Normal host return must reject incomplete work');
   let incompleteRejections=0;const onIncomplete=({detail})=>{if(detail.code==='host_run_incomplete'&&detail.event.mission_id===liveMid)incompleteRejections++};
   document.querySelector('#mission-control').addEventListener('residual:mission-rejected',onIncomplete);
   hostRunResolve({status:'returned_without_completion'});deferHost=false;await new Promise(r=>setTimeout(r,350));
   const settledTranscript=localStorage.getItem(sk),settledTurns=JSON.parse(settledTranscript).turns.filter(turn=>turn.role==='assistant'&&turn.mission_id===liveMid);
   check('normal host settlement emits one incomplete rejection and releases world controls',incompleteRejections===1&&settledTurns.length===1&&settledTurns[0].status==='INCOMPLETE'&&settledTurns[0].text.includes('without a verified completion')&&!document.querySelector('#mc-new-chat').disabled&&!document.querySelector('#mc-clear-evidence').disabled&&!document.querySelector('#mc-delete-chat').disabled&&!document.querySelector('#mc-remember-evidence').disabled&&!document.querySelector('#mc-run').disabled&&document.querySelector('#mc-stop').disabled&&document.querySelector('#mc-run-state').textContent.includes('rejected'));
   check('engineer consumes normal host incomplete rejection',[...document.querySelectorAll('#mc-engineer-timeline strong')].at(-1)?.textContent==='Mission evidence rejected · host_run_incomplete');
   check('normal host settlement accepts no result artifacts previews transcript lineage or evidence',noCoreAcceptance()&&noWrapperAcceptance(liveMid,'RETURNED WITHOUT COMPLETION ACCEPTED BUILD'));
   const incompleteBundle=bundleFor('RETURNED WITHOUT COMPLETION ACCEPTED BUILD'),incompleteChain=await makeChain(liveMid,'POST INCOMPLETE LATE VALID EVIDENCE',incompleteBundle);for(const frame of incompleteChain.frames)emit(JSON.parse(frame));emit(completion(liveMid,incompleteChain.root,incompleteBundle,incompleteChain.result));await tick();
   check('valid evidence and mission_finished after incomplete host settlement remain fenced',incompleteRejections===1&&localStorage.getItem(sk)===settledTranscript&&noCoreAcceptance()&&noWrapperAcceptance(liveMid,incompleteBundle.summary));
   emit(JSON.parse(await lateEvidence(liveMid,incompleteChain,true)));await tick();
   check('tampered evidence after incomplete host settlement cannot reopen or repersist the request',incompleteRejections===1&&localStorage.getItem(sk)===settledTranscript&&noCoreAcceptance()&&noWrapperAcceptance(liveMid,incompleteBundle.summary));
   emit({kind:'mission_started',mission_id:liveMid,data:{}});
   for(const frame of incompleteChain.frames)emit(JSON.parse(frame));
   emit(completion(liveMid,incompleteChain.root,incompleteBundle,incompleteChain.result));
   await tick();
   check('duplicate mission_started after incomplete settlement cannot reopen core or world',incompleteRejections===1&&localStorage.getItem(sk)===settledTranscript&&noCoreAcceptance()&&noWrapperAcceptance(liveMid,incompleteBundle.summary)&&document.querySelector('#mc-run-state').textContent.includes('rejected'));
   emit(JSON.parse(await lateEvidence(liveMid,incompleteChain,true)));emit(completion(liveMid,incompleteChain.root,incompleteBundle,incompleteChain.result));await tick();
   let rejectedDownloadAttempts=0;const rejectedCreateObjectURL=URL.createObjectURL;URL.createObjectURL=blob=>{rejectedDownloadAttempts++;return rejectedCreateObjectURL.call(URL,blob)};try{document.querySelector('#mc-download').click()}finally{URL.createObjectURL=rejectedCreateObjectURL}
   check('tampered projection after duplicate start preserves exactly-once incomplete settlement and released controls',incompleteRejections===1&&localStorage.getItem(sk)===settledTranscript&&JSON.parse(localStorage.getItem(sk)).turns.filter(turn=>turn.role==='assistant'&&turn.mission_id===liveMid).length===1&&noCoreAcceptance()&&noWrapperAcceptance(liveMid,incompleteBundle.summary)&&rejectedDownloadAttempts===0&&!document.querySelector('#mc-new-chat').disabled&&!document.querySelector('#mc-clear-evidence').disabled&&!document.querySelector('#mc-delete-chat').disabled&&!document.querySelector('#mc-remember-evidence').disabled&&!document.querySelector('#mc-run').disabled&&document.querySelector('#mc-stop').disabled&&document.querySelector('#mc-run-state').textContent.includes('rejected'));
   document.querySelector('#mission-control').removeEventListener('residual:mission-rejected',onIncomplete);

   const cliMid='m-'+'d'.repeat(32),cliBundle=bundleFor('SETTLED CLI REPLAY ACCEPTED BUILD'),cliChain=await makeChain(cliMid,'SETTLED CLI REPLAY EVIDENCE',cliBundle);
   emit({kind:'mission_started',mission_id:cliMid,data:{}});
   check('genuinely new CLI mission IDs remain admissible after settled-ID fencing',document.querySelector('#mc-run-state').textContent.includes(`Running ${cliMid}`)&&noCoreAcceptance()&&localStorage.getItem(sk)===settledTranscript);
   emit({kind:'mission_error',mission_id:cliMid,data:{}});
   emit({kind:'mission_started',mission_id:cliMid,data:{}});for(const frame of cliChain.frames)emit(JSON.parse(frame));emit(completion(cliMid,cliChain.root,cliBundle,cliChain.result));await tick();
   check('mission_error permanently fences duplicate starts and valid replay without duplicate world settlement',localStorage.getItem(sk)===settledTranscript&&noCoreAcceptance()&&noWrapperAcceptance(cliMid,cliBundle.summary)&&!document.querySelector('#mc-new-chat').disabled&&!document.querySelector('#mc-clear-evidence').disabled&&!document.querySelector('#mc-run').disabled&&document.querySelector('#mc-stop').disabled);

   failNextHost=true;liveMid=await beginMission('Submission failure must fence its released request');failNextHost=false;
   const failedTranscript=localStorage.getItem(sk),failedBundle=bundleFor('SUBMISSION FAILURE REPLAY ACCEPTED BUILD'),failedChain=await makeChain(liveMid,'SUBMISSION FAILURE REPLAY EVIDENCE',failedBundle);
   emit({kind:'mission_started',mission_id:liveMid,data:{}});for(const frame of failedChain.frames)emit(JSON.parse(frame));emit(completion(liveMid,failedChain.root,failedBundle,failedChain.result));await tick();
   check('submission failure fences late duplicate start and replay after wrapper release',localStorage.getItem(sk)===failedTranscript&&JSON.parse(failedTranscript).turns.filter(turn=>turn.mission_id===liveMid).length===1&&noCoreAcceptance()&&noWrapperAcceptance(liveMid,failedBundle.summary)&&!document.querySelector('#mc-new-chat').disabled&&!document.querySelector('#mc-clear-evidence').disabled&&!document.querySelector('#mc-delete-chat').disabled&&!document.querySelector('#mc-remember-evidence').disabled&&!document.querySelector('#mc-run').disabled&&document.querySelector('#mc-stop').disabled);

   deferHost=true;liveMid=await beginMission('Stale host finalization must not clear a new CLI mission');const staleHostMid=liveMid;
   emit({kind:'mission_error',mission_id:staleHostMid,data:{}});
   const staleMid='m-'+'e'.repeat(32),staleBundle=bundleFor('STALE HOST FINALIZATION REPLAY ACCEPTED'),staleChain=await makeChain(staleMid,'STALE HOST FINALIZATION EVIDENCE',staleBundle);
   emit({kind:'mission_started',mission_id:staleMid,data:{}});emit(JSON.parse(staleChain.frames[0]));
   const staleTranscript=localStorage.getItem(sk),staleHostTurns=JSON.parse(staleTranscript).turns.filter(turn=>turn.role==='assistant'&&turn.mission_id===staleHostMid);
   hostRunResolve({status:'stale_host_return'});deferHost=false;await new Promise(r=>setTimeout(r,350));
   check('stale host finalization preserves new CLI identity seq0 controls and exactly-once world settlement',document.querySelector('#mc-count').textContent==='1'&&document.querySelector('#mc-events').textContent.includes('STALE HOST FINALIZATION EVIDENCE')&&document.querySelector('#mc-run-state').textContent.includes('Working')&&document.querySelector('#mc-run').disabled&&!document.querySelector('#mc-stop').disabled&&noCoreAcceptance()&&localStorage.getItem(sk)===staleTranscript&&staleHostTurns.length===1&&staleHostTurns[0].status==='INCOMPLETE');
   emit({kind:'mission_error',mission_id:staleMid,data:{}});
   emit({kind:'mission_started',mission_id:staleMid,data:{}});for(const frame of staleChain.frames)emit(JSON.parse(frame));emit(completion(staleMid,staleChain.root,staleBundle,staleChain.result));await tick();await new Promise(r=>setTimeout(r,350));
   let staleDownloadAttempts=0;const staleCreateObjectURL=URL.createObjectURL;URL.createObjectURL=blob=>{staleDownloadAttempts++;return staleCreateObjectURL.call(URL,blob)};try{document.querySelector('#mc-download').click()}finally{URL.createObjectURL=staleCreateObjectURL}
   check('settled new CLI valid replay after stale host return cannot accept persist settle or download',localStorage.getItem(sk)===staleTranscript&&JSON.parse(localStorage.getItem(sk)).turns.filter(turn=>turn.role==='assistant'&&turn.mission_id===staleHostMid).length===1&&noCoreAcceptance()&&noWrapperAcceptance(staleMid,staleBundle.summary)&&staleDownloadAttempts===0&&!document.querySelector('#mc-run-state').textContent.includes('PASSED')&&!document.querySelector('#mc-new-chat').disabled&&!document.querySelector('#mc-clear-evidence').disabled&&!document.querySelector('#mc-delete-chat').disabled&&!document.querySelector('#mc-remember-evidence').disabled&&!document.querySelector('#mc-run').disabled&&document.querySelector('#mc-stop').disabled);
   emit({kind:'mission_started',mission_id:staleMid,data:{}});emit(JSON.parse(await lateEvidence(staleMid,staleChain,true)));emit(completion(staleMid,staleChain.root,staleBundle,staleChain.result));await tick();
   check('settled new CLI tampered replay after stale host return remains fenced without duplicate settlement',localStorage.getItem(sk)===staleTranscript&&JSON.parse(localStorage.getItem(sk)).turns.filter(turn=>turn.role==='assistant'&&turn.mission_id===staleHostMid).length===1&&noCoreAcceptance()&&noWrapperAcceptance(staleMid,staleBundle.summary)&&!document.querySelector('#mc-run-state').textContent.includes('PASSED')&&!document.querySelector('#mc-new-chat').disabled&&!document.querySelector('#mc-run').disabled&&document.querySelector('#mc-stop').disabled);

   deferHost=true;liveMid=await beginMission('Valid completion uses the same proof');const accepted=bundleFor('VERIFIED ACCEPTED BUILD'),acceptedChain=await makeChain(liveMid,'VERIFIED EVIDENCE',accepted);for(const frame of acceptedChain.frames)emit(JSON.parse(frame));
   subtle.digest=(...args)=>new Promise((resolve,reject)=>{finishDigest=()=>originalDigest.apply(subtle,args).then(resolve,reject)});
   emit(completion(liveMid,acceptedChain.root,accepted,acceptedChain.result));
   check('valid completion renders no core acceptance before its digest resolves',noCoreAcceptance());
   check('valid completion gives wrappers no acceptance or persistence before proof',noWrapperAcceptance(liveMid,accepted.summary));
   hostRunResolve();deferHost=false;await tick();
   check('host request settlement does not release acceptance before proof',noCoreAcceptance()&&noWrapperAcceptance(liveMid,accepted.summary));
   check('pending proof retains world conversation controls until verified settlement',document.querySelector('#mc-new-chat').disabled&&document.querySelector('#mc-clear-evidence').disabled&&document.querySelector('#mc-delete-chat').disabled&&document.querySelector('#mc-remember-evidence').disabled);
   finishDigest();subtle.digest=originalDigest;await tick();
   check('valid completion renders core result artifacts and inline preview only after proof',!document.querySelector('#mc-result').hidden&&!document.querySelector('#mc-artifacts').hidden&&!!document.querySelector('#mc-inline-preview'));
   check('engineer consumes core verified completion event',document.querySelector('#mc-chat').textContent.includes('Artifact bundle ready'));
   const acceptedState=JSON.parse(localStorage.getItem(sk));check('world persists accepted build only after core proof',acceptedState.continueFrom===liveMid&&acceptedState.lastBuildMission===liveMid&&acceptedState.lastBundle.summary===accepted.summary);
   const savedEvidence=JSON.parse(localStorage.getItem(ek));check('world persists evidence only after core proof',savedEvidence.mission_id===liveMid&&savedEvidence.trace_root===acceptedChain.root&&savedEvidence.frames.length===2&&savedEvidence.frames.every((frame,index)=>frame===acceptedChain.frames[index]));
   check('accepted live completion keeps authoritative guest trace caveat',verdict().includes('guest trace.jsonl and verify-trace remain authoritative'));
   let downloadBlob;const createObjectURL=URL.createObjectURL;URL.createObjectURL=blob=>{downloadBlob=blob;return createObjectURL.call(URL,blob)};document.querySelector('#mc-download').click();await tick();URL.createObjectURL=createObjectURL;
   const downloaded=JSON.parse(await downloadBlob.text());
   check('download contains only the exact verified result and proof frames',downloaded.summary.result.values.build.summary===accepted.summary&&downloaded.summary.result.trace_root===acceptedChain.root&&downloaded.projection_frames.length===2&&downloaded.projection_frames.every((frame,index)=>frame===acceptedChain.frames[index]));
   check('download terminal event carries the verified result digest',downloaded.events.length===2&&downloaded.events[0].kind==='run_started'&&downloaded.events[1].kind==='run_finished'&&downloaded.events[1].data.result_sha256===acceptedChain.resultSha256);
   const acceptedTranscript=localStorage.getItem(sk),acceptedEvidence=localStorage.getItem(ek),acceptedRunState=document.querySelector('#mc-run-state').textContent,replayedAccepted=bundleFor('REPLAY AFTER ACCEPTED BUILD'),replayedAcceptedChain=await makeChain(liveMid,'REPLAY AFTER ACCEPTED EVIDENCE',replayedAccepted);
   emit({kind:'mission_started',mission_id:liveMid,data:{}});for(const frame of replayedAcceptedChain.frames)emit(JSON.parse(frame));emit(completion(liveMid,replayedAcceptedChain.root,replayedAccepted,replayedAcceptedChain.result));await tick();
   check('accepted completion permanently fences duplicate starts and valid replay exactly once',localStorage.getItem(sk)===acceptedTranscript&&localStorage.getItem(ek)===acceptedEvidence&&document.querySelector('#mc-answer').textContent===accepted.summary&&document.querySelector('#mc-run-state').textContent===acceptedRunState&&!document.querySelector('#mc-chat').textContent.includes(replayedAccepted.summary)&&!document.querySelector('#mc-new-chat').disabled&&!document.querySelector('#mc-clear-evidence').disabled&&!document.querySelector('#mc-run').disabled&&document.querySelector('#mc-stop').disabled);
   ui.destroy();
   const {mountMissionControl:mountCore}=await import('/demo/vm/mission-control.js');
   let coreUi=mountCore({ready:()=>true,focus(){},run(){},mailbox(){}});
   const fenced=bundleFor('FENCED ACCEPTED BUILD'),fencedMid='m-'+'c'.repeat(32),fencedChain=await makeChain(fencedMid,'FENCED EVIDENCE',fenced);
   const emitCore=value=>{const decoded=JSON.stringify(value),encoded=btoa(decoded).replaceAll('+','-').replaceAll('/','_');coreUi.onOutput('\x1b]777;RESIDUAL;'+encoded+'\x07')};
   emitCore({kind:'mission_started',mission_id:fencedMid,data:{}});for(const frame of fencedChain.frames)emitCore(JSON.parse(frame));
   subtle.digest=(...args)=>new Promise((resolve,reject)=>{finishDigest=()=>originalDigest.apply(subtle,args).then(resolve,reject)});
   emitCore(completion(fencedMid,fencedChain.root,fenced,fencedChain.result));coreUi.clearEvidence();finishDigest();subtle.digest=originalDigest;await tick();
   check('clear generation fences delayed proof from repainting accepted presentation',noCoreAcceptance()&&document.querySelector('#mc-events').textContent===''&&!document.querySelector('#mc-chat').textContent.includes(fenced.summary));
   emitCore({kind:'mission_started',mission_id:fencedMid,data:{}});for(const frame of fencedChain.frames)emitCore(JSON.parse(frame));emitCore(completion(fencedMid,fencedChain.root,fenced,fencedChain.result));await tick();
   check('Clear also fences duplicate starts and valid replay after generation invalidation',noCoreAcceptance()&&document.querySelector('#mc-events').textContent===''&&!document.querySelector('#mc-chat').textContent.includes(fenced.summary));
   coreUi.destroy();
   let resolveCleanupRun,cleanupRejections=0;
   const cleanupUi=mountCore({ready:()=>true,focus(){},run(){return new Promise(resolve=>{resolveCleanupRun=resolve})},mailbox(){}});
   cleanupUi.element.addEventListener('residual:mission-rejected',()=>{cleanupRejections++});
   cleanupUi.element.querySelector('#mc-mode').value='audit';cleanupUi.element.querySelector('#mc-mode').dispatchEvent(new Event('change'));cleanupUi.element.querySelector('#mc-prompt').value='Clear before incomplete host settlement';cleanupUi.element.querySelector('#mc-form').requestSubmit();await tick();
   cleanupUi.clearEvidence();resolveCleanupRun({status:'cleared'});await tick();
   check('Clear generation fences normal host incomplete rejection and repaint',cleanupRejections===0&&cleanupUi.element.querySelector('#mc-events').textContent===''&&cleanupUi.element.querySelector('#mc-result').hidden);
   cleanupUi.element.querySelector('#mc-prompt').value='Destroy before incomplete host settlement';cleanupUi.element.querySelector('#mc-form').requestSubmit();await tick();
   cleanupUi.destroy();resolveCleanupRun({status:'destroyed'});await tick();
   check('destroy generation fences normal host incomplete rejection after teardown',cleanupRejections===0&&!cleanupUi.element.isConnected);
   return checks;
  });
  assert.equal(result.length,91);console.log(JSON.stringify({passed:result.length,checks:result}));
 }finally{if(browser)await browser.close();server.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
