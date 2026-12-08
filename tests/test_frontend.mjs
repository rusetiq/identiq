import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import fs from 'node:fs';
function harness(frameScheduler=false){
  const elements=new Map(),timers=[],frames=new Map();
  const element=()=>({classList:{toggle(){}},textContent:'',hidden:false});
  let now=100;
  const context=vm.createContext({document:{getElementById:id=>{if(!elements.has(id))elements.set(id,element());return elements.get(id);}},performance:{now:()=>now},setTimeout:fn=>timers.push(fn)});
  let frameId=0;
  if(frameScheduler)Object.assign(context,{
    requestAnimationFrame(callback){frames.set(++frameId,callback);return frameId;},
    cancelAnimationFrame(id){frames.delete(id);},
  });
  vm.runInContext(fs.readFileSync('static/live-face.js','utf8')+'\nthis.Tracker=FaceTracker;',context);
  const canvas={dataset:{},getContext:()=>({clearRect(){}})},video={videoWidth:0};
  const create=options=>new context.Tracker({canvas,video,onUpdate(){},capture:()=> 'frame',...options});
  return {create,elements,timers,frames,tick:async()=>{now+=500;timers.shift()?.();await new Promise(resolve=>setImmediate(resolve));},setTime:t=>now=t};
}
test('paused preview makes no camera request, then resumes',async()=>{
  const h=harness();let paused=true,requests=0;
  const tracker=h.create({pause:()=>paused,request:async()=>{requests++;return {status:'ready',face_count:1};}});
  tracker.start();await h.tick();assert.equal(requests,0);
  paused=false;await h.tick();assert.equal(requests,1);assert.equal(tracker.readyStreak,1);tracker.stop();
});
test('old preview responses cannot overwrite a newer recognition frame',()=>{
  const h=harness(),tracker=h.create({request:async()=>({})});tracker.running=true;
  tracker.accept({status:'ready',face_count:2},'new',100);
  tracker.accept({status:'adjust',face_count:0},'old',90);
  assert.equal(tracker.analysis.image,'new');
  h.setTime(200);tracker.invalidate();tracker.accept({status:'ready',face_count:1},'old-mode',150);
  assert.equal(tracker.analysis,null);tracker.stop();
});
test('turning camera off discards pending preview results',async()=>{
  const h=harness();let resolve;
  const tracker=h.create({request:()=>new Promise(r=>resolve=r)});
  tracker.start();tracker.stop();resolve({status:'ready',face_count:1});await new Promise(r=>setImmediate(r));
  assert.equal(tracker.analysis,null);assert.equal(tracker.running,false);assert.equal(tracker.canvas.dataset.faceCount,'0');
});

test('multiple scan results share one overlay paint and stopping cancels pending paints',()=>{
  const h=harness(true),tracker=h.create({request:async()=>({})});
  const painted=[];
  tracker.render=()=>painted.push(tracker.highlights[0].label);
  for(const label of ['first','second','latest'])tracker.highlightGroup([{label}]);
  assert.equal(h.frames.size,1);
  const [[id,paint]]=h.frames;h.frames.delete(id);paint();
  assert.deepEqual(painted,['latest']);
  tracker.highlightGroup([{label:'stopped'}]);
  tracker.stop();
  assert.equal(h.frames.size,0);
});

test('repeated empty frames leave the displayed camera status intact',()=>{
  const h=harness(), tracker=h.create({});
  tracker.running=true;
  const empty={status:'adjust',message:'No faces detected.',face_count:0,faces:[]};
  tracker.status(empty);
  let writes=0;
  for (const [id, property] of [
    ['tracking-title','textContent'], ['tracking-detail','textContent'], ['tracking-metrics','hidden'],
    ['face-metric','textContent'], ['face-metric','title'], ['clarity-metric','textContent'],
  ]) {
    const element=h.elements.get(id);
    let value=element[property];
    Object.defineProperty(element,property,{get:()=>value,set:next=>{value=next;writes++;}});
  }
  for (let i=0;i<100;i++) tracker.status(empty);
  assert.equal(writes,0);
  tracker.status({status:'ready',message:'Face found.',face_count:1,ready_count:1,faces:[{}]});
  assert.equal(h.elements.get('tracking-title').textContent,'Face detected');
  assert.equal(h.elements.get('face-metric').textContent,'1 faces · 1 ready');
  assert.equal(writes,3);
});

test('attendance refresh replaces changed records and preserves controls for other people',()=>{
  const body={rows:[],dataset:{sessionId:'4'},get firstElementChild(){return this.rows[0]||null;},insertBefore(row,next){
    row.remove();
    this.rows.splice(next ? this.rows.indexOf(next) : this.rows.length,0,row);
  }};
  const controls=new Map();
  const get=id=>{
    if(id==='attendance-roster')return {querySelector:()=>body};
    if(!controls.has(id))controls.set(id,{value:''});
    return controls.get(id);
  };
  let builds=0;
  function rosterRow(session,person){
    builds++;
    return {dataset:{recordId:String(person.id)},
      get nextElementSibling(){return body.rows[body.rows.indexOf(this)+1]||null;}, remove(){
      const index=body.rows.indexOf(this);
      if(index!==-1)body.rows.splice(index,1);
    },replaceWith(other){body.rows.splice(body.rows.indexOf(this),1,other);}};
  }
  const context=vm.createContext({$:get,rosterRow,updateControls(){}});
  const source=fs.readFileSync('static/app.js','utf8');
  vm.runInContext(source.slice(source.indexOf('function refreshRosterRow('),source.indexOf("$('roster-search').oninput")),context);
  const detail={id:4,name:'Morning',status:'active',counts:{},roster:
    Array.from({length:1000},(_,i)=>({id:i+1,name:String(i),status:'pending'}))};
  context.renderRoster(detail);
  const first=body.rows[0],second=body.rows[1];
  detail.roster[1].status='present';
  detail.roster.filter=()=>{throw new Error('A one-row refresh must not walk the entire roster');};
  context.renderRoster(detail,[detail.roster[1]]);
  delete detail.roster.filter;
  assert.equal(builds,1001);
  assert.equal(body.rows[0],first);
  assert.notEqual(body.rows[1],second);
  const last=body.rows.at(-1);
  detail.roster.unshift(detail.roster.pop());
  context.renderRoster(detail);
  assert.equal(body.rows[0],last);
  assert.equal(body.rows[1],first);
  assert.equal(builds,1001);
  get('roster-filter').value='present';
  context.renderRoster(detail,[]);
  assert.deepEqual(body.rows.map(r=>r.dataset.recordId),['2']);
});

test('roster control scans run only when the disabled state changes',()=>{
  const button={disabled:false,dataset:{unavailable:'false'}}, unavailable={disabled:true,dataset:{unavailable:'true'}};
  const select={disabled:false}, scans=[];
  const state={attendanceBusy:false,enrolling:false};
  const context=vm.createContext({state,document:{querySelectorAll(query){
    scans.push(query);
    return query.endsWith('button')?[button,unavailable]:[select];
  }}});
  const source=fs.readFileSync('static/app.js','utf8');
  vm.runInContext(source.slice(source.indexOf('let rosterButtonsBusy'),source.indexOf('function updateControls(')),context);
  context.updateRosterControls();
  assert.equal(scans.length,0);
  state.attendanceBusy=true;
  context.updateRosterControls();
  context.updateRosterControls();
  assert.equal(scans.length,2);
  assert.equal(button.disabled,true);
  assert.equal(select.disabled,true);
  state.attendanceBusy=false;
  state.enrolling=true;
  context.updateRosterControls();
  assert.equal(scans.length,3);
  assert.equal(button.disabled,false);
  assert.equal(unavailable.disabled,true);
  assert.equal(select.disabled,true);
  state.enrolling=false;
  context.updateRosterControls();
  assert.equal(select.disabled,false);
});

test('roster changes replace only matching records in the existing order',()=>{
  const context=vm.createContext({});
  const source=fs.readFileSync('static/app.js','utf8');
  vm.runInContext(source.slice(source.indexOf('function mergeAttendanceRoster('),source.indexOf('async function refreshAttendance(')),context);
  const first={id:3}, last={id:9}, updated={id:7,status:'present'};
  const merged=context.mergeAttendanceRoster({roster:[first,{id:7,status:'pending'},last]},
    {id:10,roster_revision:'2',roster_changes:[updated]});
  assert.equal(merged.roster[0],first);
  assert.equal(merged.roster[1],updated);
  assert.equal(merged.roster[2],last);
  assert.equal(merged.roster_revision,'2');
  assert.equal(merged.roster_changes,undefined);
  const movements=Array.from({length:200},(_,index)=>({id:200-index}));
  const previous={...merged,movements};
  const idle=context.mergeAttendanceRoster(previous,{roster_changes:[],movement_changes:[]});
  assert.equal(idle.movements,movements);
  const next=context.mergeAttendanceRoster(previous,{roster_changes:[],movement_changes:[{id:201}]});
  assert.equal(next.movements.length,200);
  assert.equal(next.movements[0].id,201);
  assert.equal(next.movements[1],movements[0]);
  assert.equal(next.movements[199].id,2);
  assert.equal(next.movement_changes,undefined);
});

test('walk-by summary distinguishes one provisional frame from an existing check-in',async()=>{
  function element(){return {children:[],append(...items){this.children.push(...items);},replaceChildren(...items){this.children=items;}};}
  const holder=element(), results=[], events=[], refreshes=[], toasts=[];
  const state={movementMode:'check_in',viewedAttendance:{id:4}};
  const room={connected:true,source:true};
  const context=vm.createContext({$:()=>holder,document:{createElement:element},performance:{now:()=>500},
    walkbyLog:{record:(_,lines)=>events.push([...lines])},state,showCameraNames(){},liveTracker:{highlightGroup(){}},
    result:(...args)=>results.push(args),window:{sharedRoom:room},
    refreshAttendance:async id=>refreshes.push(id),toast:message=>toasts.push(message)});
  const source=fs.readFileSync('static/app.js','utf8');
  vm.runInContext(source.slice(source.indexOf('async function showGroupResults('),source.indexOf('async function enroll(')),context);
  const streaks=new Map(), scan=faces=>context.showGroupResults({faces},streaks,4);
  await scan([{status:'adjust',code:'too_small'}]);
  await scan([{status:'adjust',code:'blurry'}]);
  const face={status:'matched',person:{name:'Sample',id:1}};
  await scan([{...face,attendance:{status:'confirming',confirmations:1,required_confirmations:3,attendance_status:'present'}}]);
  await scan([]);
  assert.deepEqual(events.slice(0,4),[['Face too far away'],['Blurry face'],['Sample · Provisional match · 1 of 3 confirmations · already marked present in this session'],[]]);
  assert.deepEqual(results.at(-1),['Sample','Last pass had 1 of 3 confirming frames. Already marked present in this session.','warning']);
  const present = {...face,attendance:{status:'present',campus_state:'on_campus',newly_moved:false}};
  await scan([present]);
  const previousRow = holder.children[0];
  await scan([present]);
  assert.equal(holder.children[0],previousRow);
  await scan([]);
  assert.deepEqual(results.at(-1),['Sample','Already checked in for this session.','matched']);
  const saved = {...face,attendance:{...present.attendance,newly_moved:true}};
  await scan([saved]);
  assert.deepEqual(toasts,['Sample checked in']);
  assert.deepEqual(refreshes,[]);
  room.connected=false;
  await scan([saved]);
  room.connected=true;
  state.viewedAttendance={id:9};
  await scan([saved]);
  assert.deepEqual(refreshes,[4,4]);
});

test('walk-by log separates visits and ignores repeated frames and idle time', () => {
  const rows = [];
  const list = {
    children: rows, prepend: row => rows.unshift(row), replaceChildren: () => { rows.length = 0; },
    get lastElementChild() { return {remove: () => rows.pop()}; },
  };
  const context = vm.createContext({$: () => list, document: {createElement: () => ({})}, performance: {timeOrigin: 1000, now: () => 305}});
  const source = fs.readFileSync('static/app.js', 'utf8');
  vm.runInContext(source.slice(source.indexOf('function createWalkbyLog('), source.indexOf('async function scan(')), context);
  const log = vm.runInContext('walkbyLog', context);
  log.start(1);
  for (const [index, text] of ['', 'Blurry face', 'Blurry face', '', '', 'Check-in saved'].entries())
    log.record(index, text ? [text] : []);
  assert.deepEqual(rows.map(row => row.textContent.slice(row.textContent.indexOf('Pass'))),
    ['Pass 2 · Check-in saved', 'Pass 1 · No face in frame', 'Pass 1 · Blurry face']);
  log.record(50, ['Second check-in saved'], true, {captureWaitMs:14,processingMs:26,uploadMs:5});
  assert.match(rows[0].textContent, /matching frame \+45 ms, saved response \+300 ms/);
  assert.match(rows[0].textContent, /held before upload 14 ms · server request 26 ms including 5 ms upload/);
  for (let i = 0; i < 120; i++) log.record(i, [String(i)]);
  assert.equal(rows.length, 100);
  log.start(2);
  assert.equal(rows.length, 0);
});
