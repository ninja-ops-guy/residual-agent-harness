import test from 'node:test';
import assert from 'node:assert/strict';
import {storeEvidence,loadEvidence,clearLocalConversation} from '../demo/vm/mission-control-world.js';
import {verifyEvidenceChain,verifyMissionResultBinding} from '../demo/vm/mission-control.js';
import {createHash,webcrypto} from 'node:crypto';
if(!globalThis.crypto)globalThis.crypto=webcrypto;
const id='c-'+'a'.repeat(32),mid='m-'+'b'.repeat(32),ev='residual.chat.evidence.v1.'+id,session='residual.chat.session.v2.'+id;
function setup(){const map=new Map();globalThis.localStorage={getItem:k=>map.get(k)??null,setItem:(k,v)=>map.set(k,v),removeItem:k=>map.delete(k)};return map}
const payload=()=>({mission_id:mid,frames:['exact canonical frame'],trace_root:'root',truncated:false});
test('persistence roundtrips exact projection bytes and binding',()=>{setup();assert.equal(storeEvidence(id,payload()),true);assert.deepEqual(loadEvidence(id),payload())});
test('clear evidence preserves transcript and unrelated origin data',()=>{const m=setup();m.set(session,'chat');m.set('other','keep');storeEvidence(id,payload());assert.ok(clearLocalConversation(id,{evidenceOnly:true}));assert.equal(loadEvidence(id),null);assert.equal(m.get(session),'chat');assert.equal(m.get('other'),'keep')});
test('conversation deletion clears session evidence index and current',()=>{const m=setup();m.set(session,'chat');m.set('residual.chat.current.v2',id);m.set('residual.chat.index.v2',JSON.stringify([{id}]));storeEvidence(id,payload());assert.ok(clearLocalConversation(id));assert.equal(m.has(session),false);assert.equal(m.has(ev),false);assert.equal(m.has('residual.chat.current.v2'),false);assert.equal(m.get('residual.chat.index.v2'),'[]')});
test('storage truncation preserves prefix and marks incomplete',()=>{setup();assert.ok(storeEvidence(id,{...payload(),frames:['first','x'.repeat(300000)]}));assert.deepEqual(loadEvidence(id).frames,['first']);assert.equal(loadEvidence(id).truncated,true)});
test('quota failure removes stale projection and reports failure',()=>{const m=setup();m.set(ev,'stale');localStorage.setItem=()=>{throw Error('quota')};assert.equal(storeEvidence(id,payload()),false);assert.equal(m.has(ev),false)});
test('denied deletion reports failure and does not overwrite',()=>{const m=setup();m.set(ev,'stale');localStorage.removeItem=()=>{throw Error('denied')};assert.equal(storeEvidence(id,payload()),false);assert.equal(clearLocalConversation(id),false);assert.equal(m.get(ev),'stale')});
test('restoration rejects malformed oversized and excessive-frame storage',()=>{const m=setup();for(const value of ['{','x'.repeat(300001),JSON.stringify({...payload(),frames:Array(301).fill('x')})]){m.set(ev,value);assert.equal(loadEvidence(id),null)}});
test('unavailable storage restores no evidence',()=>{setup();localStorage.getItem=()=>{throw Error('denied')};assert.equal(loadEvidence(id),null)});

const zero='0'.repeat(64);
const canonical=value=>Array.isArray(value)?`[${value.map(canonical).join(',')}]`:value&&typeof value==='object'?`{${Object.keys(value).sort().map(key=>`${JSON.stringify(key)}:${canonical(value[key])}`).join(',')}}`:JSON.stringify(value);
const digest=text=>createHash('sha256').update(text).digest('hex');
function ledgerEvent(missionId,seq,kind,data,previous){
 const committed=canonical({data,kind,previous,seq,time_ns:seq+1}),sha256=digest(committed),text=committed.replace(',"time_ns":',`,"sha256":"${sha256}","time_ns":`);
 return {text,frame:`{"data":${text},"kind":"evidence","mission_id":"${missionId}"}`,event:JSON.parse(text),sha256};
}
function projection(missionId,{terminalSeq=1,terminalDigest=true,nested=false}={}){
 const resultBody={success:true,unresolved:{},values:{build:{summary:'BOUND RESULT'}}},resultSha256=digest(canonical(resultBody));
 const started=ledgerEvent(missionId,0,'run_started',{goal:'BOUND GOAL',...(nested?{nested:{sha256:'nested lookalike'}}:{})},zero);
 const finished=ledgerEvent(missionId,terminalSeq,'run_finished',{...(terminalDigest?{result_sha256:resultSha256}:{}),success:true},started.sha256);
 const result=JSON.parse(canonical({...resultBody,trace_root:finished.sha256}));
 return {mission_id:missionId,frames:[started.frame,finished.frame],trace_root:finished.sha256,truncated:false,started,finished,result,resultSha256};
}
function completionFrame(chain,result=chain.result){
 return canonical({data:{execution:'generated_artifacts',result,status:'passed',verification:{result_bound:true,root:chain.trace_root}},kind:'mission_finished',mission_id:chain.mission_id});
}
test('complete verification requires both endpoints and returns terminal binding',async()=>{
 const chain=projection(mid),proof=await verifyEvidenceChain(chain.frames,mid,chain.trace_root);
 assert.equal(proof.ok,true);assert.equal(proof.count,2);assert.equal(proof.terminal.kind,'run_finished');assert.equal(proof.resultSha256,chain.resultSha256);
 const prefix=await verifyEvidenceChain([chain.started.frame],mid,chain.started.sha256);
 assert.equal(prefix.ok,false);assert.match(prefix.reason,/missing terminal run_finished/);
});
test('complete verification rejects noncontiguous sequence with otherwise valid links',async()=>{
 const chain=projection(mid,{terminalSeq:2}),proof=await verifyEvidenceChain(chain.frames,mid,chain.trace_root);
 assert.equal(proof.ok,false);assert.match(proof.reason,/noncontiguous sequence/);
});
test('complete verification rejects wrong first endpoint',async()=>{
 const terminal=ledgerEvent(mid,0,'run_finished',{result_sha256:zero,success:true},zero),proof=await verifyEvidenceChain([terminal.frame],mid,terminal.sha256);
 assert.equal(proof.ok,false);assert.match(proof.reason,/does not start with run_started/);
});
test('terminal result digest accepts exact result and rejects forged result bytes',async()=>{
 const chain=projection(mid),valid=await verifyMissionResultBinding(completionFrame(chain),mid,chain.trace_root,chain.resultSha256);
 assert.equal(valid.ok,true);assert.equal(valid.event.data.result.values.build.summary,'BOUND RESULT');
 const forged=JSON.parse(canonical(chain.result));forged.values.build.summary='FORGED UNBOUND RESULT';
 const invalid=await verifyMissionResultBinding(completionFrame(chain,forged),mid,chain.trace_root,chain.resultSha256);
 assert.equal(invalid.ok,false);assert.match(invalid.reason,/result digest differs/);
});
test('complete terminal digest and malformed inputs fail closed without throwing',async()=>{
 const missing=projection(mid,{terminalDigest:false}),proof=await verifyEvidenceChain(missing.frames,mid,missing.trace_root);
 assert.equal(proof.ok,false);assert.match(proof.reason,/valid result_sha256/);
 for(const frames of [null,{},[null]]){const result=await verifyEvidenceChain(frames,mid,zero);assert.equal(result.ok,false)}
 const malformed=await verifyMissionResultBinding(null,mid,zero,zero);assert.equal(malformed.ok,false);
});
test('only explicit truncation accepts a nonterminal prefix and still enforces sequence',async()=>{
 const chain=projection(mid),prefix=await verifyEvidenceChain([chain.started.frame],mid,null,{allowUnrootedPrefix:true});
 assert.equal(prefix.ok,true);assert.equal(prefix.count,1);
 const gap=projection(mid,{terminalSeq:2}),gapped=await verifyEvidenceChain(gap.frames,mid,null,{allowUnrootedPrefix:true});
 assert.equal(gapped.ok,false);assert.match(gapped.reason,/noncontiguous/);
});
test('nested digest lookalikes survive but duplicate top-level digests reject',async()=>{
 const chain=projection(mid,{nested:true}),proof=await verifyEvidenceChain(chain.frames,mid,chain.trace_root);assert.equal(proof.ok,true);
 const duplicate=chain.started.text.replace(',"sha256":',`,"sha256":"${zero}","sha256":`);
 const frame=`{"data":${duplicate},"kind":"evidence","mission_id":"${mid}"}`;
 const rejected=await verifyEvidenceChain([frame,chain.finished.frame],mid,chain.trace_root);assert.equal(rejected.ok,false);assert.match(rejected.reason,/duplicate digest/);
});
test('result binding hashes original Python-compatible number spellings',async()=>{
 const chain=projection(mid),root=chain.trace_root,bodyBytes='{"small":1e-07,"whole":1.0}',resultSha256=digest(bodyBytes);
 const resultBytes=`{"small":1e-07,"trace_root":"${root}","whole":1.0}`;
 const dataBytes=`{"result":${resultBytes},"verification":{"result_bound":true,"root":"${root}"}}`;
 const raw=`{"data":${dataBytes},"kind":"mission_finished","mission_id":"${mid}"}`;
 const bound=await verifyMissionResultBinding(raw,mid,root,resultSha256);assert.equal(bound.ok,true);assert.equal(bound.resultBytes,bodyBytes);
});
