import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

test('recognition captures available camera detail without upscaling',()=>{
  const video={videoWidth:1920,videoHeight:1080,readyState:4};
  const context=vm.createContext({state:{stream:{}},$:()=>video,captureCanvas:{}});
  const source=fs.readFileSync('static/app.js','utf8');
  vm.runInContext(source.slice(source.indexOf('function frame('),source.indexOf('async function startCamera(')),context);
  const canvas={width:0,height:0,getContext:()=>({drawImage(){}}),toDataURL:(type,quality)=>`${type}:${quality}`};
  assert.equal(context.frame(canvas,1920,.78),'image/jpeg:0.78');
  assert.deepEqual([canvas.width,canvas.height],[1920,1080]);
  video.videoWidth=640;video.videoHeight=480;
  context.frame(canvas,1920,.78);
  assert.deepEqual([canvas.width,canvas.height],[640,480]);
  video.videoWidth=1080;video.videoHeight=1920;
  context.frame(canvas,1920,.78);
  assert.deepEqual([canvas.width,canvas.height],[1080,1920]);
  const sensor = {displayWidth:720, displayHeight:1280};
  video.readyState = 1;
  let drawn;
  canvas.getContext = () => ({drawImage(source) { drawn = source; }});
  context.frame(canvas,640,.78,false,null,sensor);
  assert.equal(drawn,sensor);
  assert.deepEqual([canvas.width,canvas.height],[360,640]);
});

test('walking scan sends up to three buffered frames together and renders them in order',async()=>{
  let time=0,nextTimer=0,active=0;
  const timers=new Map(),requests=[],captures=[],rendered=[],elements=new Map();
  const advance=ms=>{
    const target=time+ms;
    while(true){
      const due=[...timers.values()].filter(timer=>timer.at<=target).sort((a,b)=>a.at-b.at)[0];
      if(!due)break;
      time=due.at;due.at+=due.interval;due.callback();
    }
    time=target;
  };
  const state={scanning:false,stream:{},generation:0,movementMode:'check_in',attendanceCaptureIntervalMs:300};
  const context=vm.createContext({window:{},state,AbortController,
    crypto:{randomUUID:()=> 'scanner'},performance:{now:()=>time},captureCanvas:{},
    $:id=>{if(!elements.has(id))elements.set(id,{value:'',textContent:''});return elements.get(id);},
    connectionIssues:new Set(),maintainCameraAwake(){},updateControls(){},
    frame(canvas,maxSide,quality){captures.push({time,maxSide,quality});return `frame at ${time}`;},
    setInterval(callback,interval){const id=++nextTimer;timers.set(id,{callback,interval,at:time+interval});return id;},
    clearInterval:id=>timers.delete(id),sleep:async ms=>advance(ms),
    liveTracker:{accept(data,image){rendered.push(image);}},walkbyLog:{start(){}},showGroupResults:async()=>{},
    apiFrame:async(path,payload)=>{
      assert.equal(active++,0,'Recognition requests must not overlap');
      requests.push({time,images:payload.images||[payload.image],ages:payload.capture_ages_ms||[payload.capture_age_ms]});
      advance(1000);active--;
      if(requests.length===3)state.scanning=false;
      const data = {face_count:2,ready_count:2,processing_ms:900,retry_after_ms:250,threshold:.65,
        faces:[{status:'matched',person:{id:1},attendance:{status:'confirming'}}]};
      return payload.images ? {scans:payload.images.map(()=>data)} : data;
    },
  });
  vm.runInContext(fs.readFileSync('static/scan-schedule.js','utf8'),context);
  const source=fs.readFileSync('static/app.js','utf8');
  vm.runInContext(source.slice(source.indexOf('async function scan('),source.indexOf('async function showGroupResults(')),context);
  await context.scan(1);
  assert.equal(requests.length,3);
  assert.ok(captures.length>=4,'Capture continues during the first request');
  for(const capture of captures){assert.equal(capture.maxSide,1920);assert.equal(capture.quality,capture.time < 1000 ? .78 : .9);}
  assert.deepEqual(requests[0],{time:0,images:['frame at 0'],ages:[0]});
  assert.equal(requests[1].time,1000);
  assert.equal(JSON.stringify(requests[1].images),JSON.stringify(['frame at 300','frame at 600','frame at 900']));
  assert.equal(JSON.stringify(requests[1].ages),JSON.stringify([700,400,100]));
  assert.deepEqual(rendered,['frame at 0','frame at 300','frame at 600','frame at 900']);
  assert.equal(timers.size,0,'Stopping scanning must clear its timers');
});

test('an empty result preserves frames captured while its inference ran',async()=>{
  let time=0,nextTimer=0;const timers=new Map(),requests=[],elements=new Map();
  const advance=ms=>{
    const target=time+ms;
    while(true){
      const due=[...timers.values()].filter(timer=>timer.at<=target).sort((a,b)=>a.at-b.at)[0];
      if(!due)break;
      time=due.at;due.at+=due.interval;due.callback();
    }
    time=target;
  };
  const state={scanning:false,stream:{},generation:0,movementMode:'check_in'};
  const context=vm.createContext({window:{},state,AbortController,crypto:{randomUUID:()=> 'scanner'},
    performance:{now:()=>time},captureCanvas:{},
    $:id=>{if(!elements.has(id))elements.set(id,{value:'',textContent:''});return elements.get(id);},
    connectionIssues:new Set(),maintainCameraAwake(){},updateControls(){},
    frame(){return `frame at ${time}`;},
    setInterval(callback,interval){const id=++nextTimer;timers.set(id,{callback,interval,at:time+interval});return id;},
    clearInterval:id=>timers.delete(id),sleep:async ms=>advance(ms),
    liveTracker:{accept(){}},walkbyLog:{start(){}},showGroupResults:async()=>{},
    apiFrame:async(path,payload)=>{
      requests.push({time,image:payload.images?.[0]||payload.image,age:payload.capture_ages_ms?.[0]??payload.capture_age_ms});
      advance(1000);
      if(requests.length===2)state.scanning=false;
      return {face_count:0,ready_count:0,faces:[],processing_ms:900,retry_after_ms:600,threshold:.65};
    },
  });
  vm.runInContext(fs.readFileSync('static/scan-schedule.js','utf8'),context);
  const source=fs.readFileSync('static/app.js','utf8');
  vm.runInContext(source.slice(source.indexOf('async function scan('),source.indexOf('async function showGroupResults(')),context);
  await context.scan(1);
  assert.equal(requests.length,2);
  assert.equal(requests[1].image,'frame at 205');
  assert.equal(requests[1].age,795);
  assert.equal(timers.size,0);
});

async function runBufferedWalkby({encodingInProgress = false, slowUpload = false, stalledEncoding = false,
  entry = false, delayedEntry = false, sharedIdle = false} = {}) {
  let time = 0, nextID = 0;
  const callbacks = new Map(), requests = [], elements = new Map(), rendered = [], captures = [];
  const captureCanvas = {}, compactCanvas = {};
  const video = {
    currentTime: 0, videoWidth: 1920, videoHeight: 1080,
    requestVideoFrameCallback(callback) { callbacks.set(++nextID, callback); return nextID; },
    cancelVideoFrameCallback(id) { callbacks.delete(id); },
  };
  const newFrame = capturedAt => {
    time = capturedAt;
    video.currentTime = capturedAt / 1000;
    for (const [id, callback] of [...callbacks]) {
      callbacks.delete(id);
      callback(time, {mediaTime: video.currentTime});
    }
  };
  let finishEncoding, tickFallback, releaseIdle;
  const imageName = image => image?.label || image;
  const state = {scanning:false, stream:{}, generation:0, movementMode:'check_in', attendanceCaptureIntervalMs:17};
  const context = vm.createContext({
    window:sharedIdle ? {sharedRoom:{snapshot:{scanner_id:'scanner'}, scanContext:()=>({})}} : {},
    state, AbortController, Promise, performance:{now:()=>time},
    crypto:{randomUUID:()=> 'scanner'}, captureCanvas, connectionIssues:new Set(),
    document:{createElement:()=>compactCanvas},
    $:id => {
      if (id === 'video') return video;
      if (!elements.has(id)) elements.set(id, {value:'', textContent:''});
      return elements.get(id);
    },
    frame(canvas, side) {
      captures.push({canvas, side, time});
      const label = `frame at ${time}`;
      const image = slowUpload ? {label, size:150000} : label;
      return time === 36 && encodingInProgress ? new Promise(resolve => { finishEncoding = () => resolve(image); }) : Promise.resolve(image);
    },
    setInterval(callback, interval) {
      assert.ok([17, 1000].includes(interval));
      if (interval === 17) tickFallback = callback;
      return interval;
    },
    setTimeout, clearTimeout, clearInterval(){}, maintainCameraAwake(){}, updateControls(){}, transientError(error) { throw error; },
    liveTracker:{accept(scan, image){rendered.push(imageName(image));}}, walkbyLog:{start(){}}, showGroupResults:async()=>{},
    apiFrame:async (path, payload, signal, onScan) => {
      const result = {face_count:0, faces:[], code:'no_face', processing_ms:40};
      requests.push({time, images:(payload.images || [payload.image]).map(imageName), age:payload.capture_age_ms});
      if (sharedIdle) {
        if (requests.length === 1) setImmediate(() => newFrame(120));
        if (requests.length === 2) {
          setImmediate(() => newFrame(138));
          return new Promise(resolve => { releaseIdle = () => resolve(result); });
        }
        if (requests.length === 3) {
          assert.equal(payload.image, 'frame at 138');
          releaseIdle();
          state.stream = null;
        }
        return result;
      }
      if (requests.length === 1) {
        newFrame(19);
        await new Promise(setImmediate);
        newFrame(36);
        await new Promise(setImmediate);
        time = delayedEntry ? 150 : stalledEncoding ? 70 : 40;
        if (stalledEncoding) {
          video.currentTime = time / 1000;
          tickFallback();
          await new Promise(setImmediate);
        }
      } else if (slowUpload) {
        if (requests.length === 2) {
          for (const capturedAt of [53, 70, 87, 104, 121]) {
            newFrame(capturedAt);
            await new Promise(setImmediate);
          }
        } else state.stream = null;
      } else if (entry && !delayedEntry) {
        if (requests.length === 3) state.stream = null;
      } else if (encodingInProgress) {
        finishEncoding();
        state.stream = null;
      } else {
        const scans = payload.images.map(()=>result);
        await onScan(scans[0], 0);
        assert.deepEqual(rendered, ['frame at 0', 'frame at 19']);
        await onScan(scans[1], 1);
        state.stream = null;
        return {scans};
      }
      return slowUpload ? {...result, upload_ms:120} : result;
    },
  });
  vm.runInContext(fs.readFileSync('static/scan-schedule.js', 'utf8'), context);
  if (entry || sharedIdle) {
    const create = context.window.IdentiqScan.captureSize;
    context.window.IdentiqScan.captureSize = (...args) => {
      const settings = create(...args);
      Object.defineProperty(settings, 'enteredScene', {get:() => time === (sharedIdle ? 138 : 19)});
      if (sharedIdle) Object.defineProperty(settings, 'stillEmpty', {get:() => time === 120});
      return settings;
    };
  }
  const source = fs.readFileSync('static/app.js', 'utf8');
  vm.runInContext(source.slice(source.indexOf('async function scan('), source.indexOf('async function showGroupResults(')), context);
  await context.scan(1, sharedIdle);
  if (sharedIdle) {
    assert.deepEqual(requests.map(request=>request.images), [['frame at 0'],['frame at 120'],['frame at 138']]);
    assert.deepEqual(rendered, ['frame at 0', 'frame at 138']);
    assert.equal(callbacks.size, 0);
    return;
  }
  const resumedAt = stalledEncoding ? 70 : 40;
  assert.deepEqual(requests, [
    {time:0, images:['frame at 0'], age:0},
    delayedEntry ? {time:150, images:['frame at 19','frame at 36'], age:undefined} :
    encodingInProgress || slowUpload || entry ? {time:resumedAt, images:['frame at 19'], age:resumedAt-19} :
      {time:40, images:['frame at 19', 'frame at 36'], age:undefined},
    ...(entry && !delayedEntry ? [{time:40, images:['frame at 36'], age:4}] : []),
    ...(slowUpload ? [{time:121, images:['frame at 36'], age:85}] : []),
  ]);
  assert.deepEqual(rendered, encodingInProgress ? ['frame at 0', 'frame at 19'] :
    ['frame at 0', 'frame at 19', 'frame at 36']);
  if (slowUpload) {
    const probe = captures.findIndex(capture => capture.side === 960);
    assert.ok(probe >= 1);
    assert.equal(captures[probe].canvas, compactCanvas);
    assert.equal(captures[probe + 1].canvas, captureCanvas);
  }
  if (stalledEncoding) assert.deepEqual(captures.map(capture => capture.time), [0, 19, 36, 70]);
  assert.equal(callbacks.size, 0);
}

test('a walk-by entry uploads before its following confirmation frame', () => runBufferedWalkby({entry:true}));
test('a delayed walk-by sends its ready backup in the same request', () => runBufferedWalkby({entry:true,delayedEntry:true}));
test('a shared walk-by can upload while a still-scene probe is in inference', () => runBufferedWalkby({sharedIdle:true}));
test('a ready walk-by frame uploads while a newer frame encodes', () => runBufferedWalkby({encodingInProgress:true}));
test('the scan loop renders streamed frames once and in order', () => runBufferedWalkby());
test('slow uploads send large frames separately in capture order', () => runBufferedWalkby({slowUpload:true}));
test('rapid capture keeps a fresh frame while an older JPEG encode stalls', () =>
  runBufferedWalkby({encodingInProgress:true, stalledEncoding:true}));

async function runFrameFallback({stalledJpeg = false, stopDuringEncode = false, directFrames = false} = {}) {
  let time = 0, notify;
  const timers = new Map(), deadlines = new Map(), elements = new Map(), sent = [];
  const video = {
    currentTime: 0, videoWidth: 1920, videoHeight: 1080,
    requestVideoFrameCallback(callback) { notify = callback; return 1; }, cancelVideoFrameCallback() {},
  };
  const state = {stream:{}, generation:0, movementMode:'check_in', attendanceCaptureIntervalMs:17};
  const context = vm.createContext({window:{}, state, AbortController, Promise, crypto:{randomUUID:()=> 'scanner'}, captureCanvas:{},
    performance:{now:()=>time}, connectionIssues:new Set(),
    $:id=>{
      if (id === 'video') return video;
      if (!elements.has(id)) elements.set(id, {value:'', textContent:''});
      return elements.get(id);
    },
    setInterval(callback, ms) { timers.set(ms, callback); return ms; },
    clearInterval:id=>timers.delete(id), maintainCameraAwake(){}, updateControls(){},
    setTimeout(callback, ms) { deadlines.set(ms, callback); return ms; },
    clearTimeout:id=>deadlines.delete(id),
    frame:()=> stalledJpeg && time === 0 ? new Promise(()=>{}) : `frame at ${time}`,
    transientError(error){throw error;},
    liveTracker:{accept(){}}, walkbyLog:{start(){}}, showGroupResults:async()=>{},
    apiFrame:async (_path, data)=>{
      sent.push(data.image);
      if (sent.length === (stalledJpeg ? 1 : 3)) state.scanning = false;
      return {code:'no_face', faces:[], processing_ms:8};
    },
  });
  vm.runInContext(fs.readFileSync('static/scan-schedule.js','utf8'), context);
  const source = fs.readFileSync('static/app.js','utf8');
  vm.runInContext(source.slice(source.indexOf('async function scan('), source.indexOf('async function showGroupResults(')), context);
  let notifyTrack, latest;
  if (directFrames) {
    const track = {};
    state.stream.getVideoTracks = () => [track];
    context.window.IdentiqScan.cameraFrames = (original, _signal, notify) => {
      assert.equal(original, track);
      notifyTrack = notify;
      return {current:now => latest && now-latest.arrivedAt < 70 ? latest : null,
        get arrivedAt() { return latest.arrivedAt; }};
    };
    context.frame = (_canvas, _size, _quality, _binary, _encoder, source) => source ? 'track '+source.timestamp : 'video';
  }
  const scanning = context.scan(1);
  await new Promise(setImmediate);
  if (directFrames) {
    latest = {timestamp:5100, arrivedAt:17};
    time = 17; notifyTrack();
    await new Promise(setImmediate);
    time = 34; notify(time, {mediaTime:.034});
    await new Promise(setImmediate);
    assert.deepEqual(sent, ['video','track 5100']);
    time = 102; video.currentTime = .102; timers.get(17)();
    await scanning;
    assert.deepEqual(sent, ['video','track 5100','video']);
    return;
  }
  if (stopDuringEncode) {
    state.scanning = false;
    state.scanAbort.abort();
    await scanning;
    assert.deepEqual(sent, []);
    assert.equal(timers.size, 0);
    assert.equal(deadlines.size, 0);
    return;
  }
  if (stalledJpeg) {
    time = 1483;
    video.currentTime = 1.483;
    timers.get(17)();
    assert.deepEqual(sent, []);
    time = 1500;
    deadlines.get(1500)();
    await scanning;
    assert.deepEqual(sent, ['frame at 1483']);
    assert.equal(timers.size, 0);
    assert.equal(deadlines.size, 0);
    return;
  }
  time = 17;
  notify(time);
  await new Promise(setImmediate);
  assert.deepEqual(sent, ['frame at 0']);

  time = 34;
  timers.get(17)();
  await new Promise(setImmediate);
  assert.deepEqual(sent, ['frame at 0']);

  time = 51;
  notify(time, {mediaTime:.051});
  await new Promise(setImmediate);
  assert.deepEqual(sent, ['frame at 0', 'frame at 51']);

  time = 68;
  video.currentTime = .01;
  notify(time, {mediaTime:.051});
  await new Promise(setImmediate);
  assert.deepEqual(sent, ['frame at 0', 'frame at 51']);

  time = 102;
  video.currentTime = .102;
  timers.get(17)();
  await scanning;
  assert.deepEqual(sent, ['frame at 0', 'frame at 51', 'frame at 102']);
  assert.equal(timers.size, 0);
}

test('a direct camera frame scans before display and a stalled track returns to video', () => runFrameFallback({directFrames:true}));
test('rapid attendance ignores duplicate callbacks and recovers when they stall', () => runFrameFallback());
test('a stalled JPEG releases the scan at the frame expiry without dropping fresh captures', () =>
  runFrameFallback({stalledJpeg:true}));
test('stopping rapid attendance releases an outstanding JPEG wait immediately', () =>
  runFrameFallback({stalledJpeg:true, stopDuringEncode:true}));

test('offline recovery discards expired and legacy frames instead of replaying them as fresh',async()=>{
  const removed=[],sent=[];
  const items=[
    {id:1,queued_at:1000,payload:{image:'old',capture_age_ms:100}},
    {id:2,queued_at:2400,payload:{image:'legacy'}},
    {id:3,queued_at:2400,payload:{image:'recent',capture_age_ms:200}},
  ];
  class Clock extends Date {static now(){return 2500;}}
  const context=vm.createContext({Date:Clock,state:{scanning:false},navigator:{onLine:true},offlineSyncing:false,
    window:{IdentiqOfflineAttendance:{entries:async()=>items,remove:async ids=>removed.push(...ids)}},
    apiFrame:async(path,payload)=>sent.push(payload),refreshOfflineQueue:async()=>{},refreshAttendance:async()=>{},toast(){},transientError:()=>false});
  const source=fs.readFileSync('static/app.js','utf8');
  vm.runInContext(source.slice(source.indexOf('async function syncOfflineAttendance('),source.indexOf('let refreshingToken')),context);
  await context.syncOfflineAttendance();
  assert.deepEqual(removed,[1,2,3]);
  assert.equal(sent.length,1);
  assert.equal(sent[0].image,'recent');
  assert.equal(sent[0].capture_age_ms,300);
});

test('attendance JPEG blobs stay binary in single and burst uploads', async()=>{
  const video={videoWidth:1920,videoHeight:1080,readyState:4};
  const jpeg=new Blob([Uint8Array.of(255,216,255,217)],{type:'image/jpeg'});
  const canvas={
    width:0,height:0,getContext:()=>({drawImage(){}}),
    toDataURL(){throw new Error('Attendance should skip base64');},
    toBlob(done,type,quality){
      assert.equal(type,'image/jpeg');
      assert.equal(quality,.78);
      queueMicrotask(()=>done(jpeg));
    },
  };
  const sent=[];
  const context=vm.createContext({state:{stream:{}},$:()=>video,captureCanvas:canvas,Blob,FormData,token:'test',
    window:{IdentiqNetwork:{request:async(path,options)=>sent.push(options)}},connectionStatus(){}});
  const source=fs.readFileSync('static/app.js','utf8');
  vm.runInContext(source.slice(source.indexOf('function frame('),source.indexOf('async function startCamera(')),context);
  vm.runInContext(source.slice(source.indexOf('function compactFrameForm('),source.indexOf('function updateCaptureControl(')),context);
  const captured=await context.frame(canvas,1920,.78,true);
  assert.equal(captured,jpeg);
  await context.apiFrame('/api/recognize/group',{image:captured,capture_age_ms:0});
  assert.equal(sent[0].body,jpeg);
  assert.equal(sent[0].rawBody,true);
  assert.equal(sent[0].headers['Content-Type'],'image/jpeg');
  assert.deepEqual(JSON.parse(sent[0].headers['X-Identiq-Frame']),{capture_age_ms:0});
  await context.apiFrame('/api/recognize/group',{images:[captured,captured],capture_ages_ms:[300,0]});
  const form=sent[1].body;
  assert.equal(form.getAll('image').length,2);
  for(const image of form.getAll('image')){
    assert.equal(image.type,'image/jpeg');
    assert.deepEqual(await image.arrayBuffer(),await jpeg.arrayBuffer());
  }
  assert.deepEqual(JSON.parse(form.get('payload')),{capture_ages_ms:[300,0]});
  await context.apiFrame('/api/recognize/group',{images:[captured,captured],capture_ages_ms:[300,0]},undefined,()=>{});
  assert.equal(sent[2].headers['Content-Type'],'application/vnd.identiq.jpeg-burst');
  assert.deepEqual(JSON.parse(sent[2].headers['X-Identiq-Frame']),
    {capture_ages_ms:[300,0],image_sizes:[jpeg.size,jpeg.size]});
  assert.deepEqual(new Uint8Array(await sent[2].body.arrayBuffer()),Uint8Array.of(255,216,255,217,255,216,255,217));
});
