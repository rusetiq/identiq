import test from 'node:test';
import assert from 'node:assert/strict';
import vm from 'node:vm';
import fs from 'node:fs';

function scheduling(globals = {}){
  const context=vm.createContext({window:{},Date,...globals});
  vm.runInContext(fs.readFileSync('static/scan-schedule.js','utf8'),context);
  return context.window.IdentiqScan;
}

test('camera follows server confirmation pacing and scans empty scenes promptly',()=>{
  const scan=scheduling();
  assert.equal(scan.delay({face_count:3,retry_after_ms:351},true),351);
  assert.equal(scan.delay({face_count:0},true),100);
  assert.equal(scan.delay({face_count:3},true),250);
  assert.equal(scan.delay({retry_after_ms:351},false),100);
  assert.equal(scan.delay({face_count:3},false),80);
  assert.equal(scan.delay({box:[.1,.1,.3,.3]},false),80);
});

test('walk-by search counts time already spent on a frame',()=>{
  const scan=scheduling();
  assert.equal(scan.delay({face_count:0},false,60),40);
  assert.equal(scan.delay({face_count:2},false,90),25);
  assert.equal(scan.delay({face_count:0},true,90),25);
  assert.equal(scan.delay({face_count:1,faces:[{status:'unknown'}]},true,70),30);
});

test('attendance pacing includes inference time while retaining a bounded delay',()=>{
  const scan=scheduling();
  assert.equal(scan.delay({face_count:3,retry_after_ms:250,processing_ms:200},true),50);
  assert.equal(scan.delay({face_count:3,retry_after_ms:250,processing_ms:800},true),40);
  assert.equal(scan.delay({face_count:3,retry_after_ms:250,processing_ms:NaN},true),250);
  assert.equal(scan.delay({face_count:3,retry_after_ms:250,processing_ms:-100},true),250);
  assert.equal(scan.delay({face_count:0,retry_after_ms:600,processing_ms:800},true),100);
});

test('invalid or extreme hints cannot create a tight loop or an unbounded wait',()=>{
  const scan=scheduling();
  assert.equal(scan.delay({face_count:1,retry_after_ms:NaN},true),250);
  assert.equal(scan.delay({face_count:1,retry_after_ms:Infinity},true),250);
  assert.equal(scan.delay({retry_after_ms:0},true),100);
  assert.equal(scan.delay({face_count:1,retry_after_ms:900000},true),1000);
});

test('rapid attendance can continue on the next video frame after a check-in',()=>{
  const scan=scheduling();
  const data={face_count:1,faces:[{status:'matched',attendance:{status:'present'}}],retry_after_ms:14,processing_ms:10};
  assert.equal(scan.delay(data,true,14,true),0);
  assert.equal(scan.delay(data,true,14,false),40);
});

test('upload budget limits large bursts on slow links and recovers on a fast link',()=>{
  const budget=scheduling().uploadBudget();
  const large={size:150000}, small={size:45000};
  assert.equal(budget.allows([large,large],large),true);
  budget.observe(120,[large]);
  assert.equal(budget.allows([large],large),false);
  assert.equal(budget.allows([small,small],large),true);
  for(let i=0;i<4;i++)budget.observe(2,[large]);
  assert.equal(budget.allows([large,large],large),true);
});

test('scan diagnostics distinguish request time from processing without retaining identities',()=>{
  const scan=scheduling();
  assert.equal(scan.last(),null);
  scan.record({processing_ms:123.4,face_count:3,image:'private photo',faces:[{person:{id:7,name:'Private Student'}}]},180.2);
  const sample=scan.last();
  assert.equal(sample.processing_ms,123.4);
  assert.equal(sample.request_ms,180);
  assert.equal(sample.face_count,3);
  assert.ok(Number.isFinite(sample.recorded_at));
  assert.doesNotMatch(JSON.stringify(sample),/Private|photo|name|image|person/);
  sample.face_count=999;
  assert.equal(scan.last().face_count,3);
});

test('older server responses still provide usable request diagnostics',()=>{
  const scan=scheduling();
  scan.record({box:[.1,.1,.3,.3]},75);
  assert.equal(scan.last().processing_ms,null);
  assert.equal(scan.last().request_ms,75);
  assert.equal(scan.last().face_count,1);
});

test('each provisional person has four queued frames and shared scenes are sent once',()=>{
  const buffer=scheduling().faceBuffer();
  const person=id=>({status:'matched',person:{id},attendance:{status:'confirming'}});
  buffer.push({image:'first',capturedAt:0});
  assert.equal(buffer.accept([person(1),person(2)],0),true);
  for(let i=1;i<=5;i++)buffer.push({image:`frame${i}`,capturedAt:i*300});
  assert.equal(buffer.take(1500).image,'frame2');
  assert.equal(buffer.take(1500).image,'frame3');
  assert.equal(buffer.take(1500).image,'frame4');
  assert.equal(buffer.take(1500).image,'frame5');
  assert.equal(buffer.take(1500),null);
  buffer.push({image:'next',capturedAt:1800});
  // A missing or ambiguous person cannot keep a provisional queue alive.
  buffer.accept([{...person(1),status:'ambiguous'},person(2)],1800);
  assert.equal(buffer.take(1800).image,'next');
  assert.equal(buffer.take(1800),null);
  buffer.push({image:'expired',capturedAt:2100});
  assert.equal(buffer.has(3601),false);
  assert.equal(buffer.take(3601),null);
  buffer.clear();
  assert.equal(buffer.accept([],4000),false);
});

test('distant and uncertain faces are retried promptly without slowing confirmation pacing',()=>{
  const scan=scheduling();
  assert.equal(scan.delay({face_count:1,faces:[{status:'adjust',code:'too_small'}],retry_after_ms:500},true),100);
  assert.equal(scan.delay({face_count:1,faces:[{status:'unknown'}],retry_after_ms:500},true),100);
  assert.equal(scan.delay({face_count:1,faces:[{status:'matched'}],retry_after_ms:351,processing_ms:0},true),351);
});

test('confirmation pacing subtracts full time since capture and chooses the earliest provisional face',()=>{
  const scan=scheduling();
  const data={face_count:3,processing_ms:50,retry_after_ms:250,faces:[
    {status:'matched',attendance:{status:'present',retry_after_ms:250}},
    {status:'matched',attendance:{status:'confirming',retry_after_ms:350}},
    {status:'matched',attendance:{status:'confirming',retry_after_ms:400}},
  ]};
  assert.equal(scan.delay(data,true,200),160);
  assert.equal(scan.delay(data,true,450),0);
});

test('camera-paced scanning overlaps inference with the next frame and cancels a stalled camera',async()=>{
  const scan=scheduling(), controller=new AbortController();
  let next=0;
  const callbacks=new Map();
  const clock=scan.frameClock({
    requestVideoFrameCallback(fn){callbacks.set(++next,fn);return next;},
    cancelVideoFrameCallback(id){callbacks.delete(id);},
  },controller.signal);
  assert.equal(scan.delay({face_count:1},false,20,true),0);
  assert.equal(scan.delay({face_count:0},true,20,true),0);
  assert.equal(scan.delay({face_count:1,retry_after_ms:191},true,20,true),191);
  clock.captured();
  let fresh=false;
  const ready=clock.ready().then(()=>{fresh=true;});
  await Promise.resolve();
  assert.equal(fresh,false);
  callbacks.get(next)();
  callbacks.delete(next);
  await ready;
  assert.equal(clock.ready(),null);
  clock.captured();
  const stalled=clock.ready();
  controller.abort();
  await stalled;
  assert.equal(callbacks.size,0);
  clock.close();
});

test('large clear matches use compact frames with regular full-detail checks',()=>{
  const size=scheduling().captureSize(), video={videoWidth:1920,videoHeight:1080};
  const face={status:'matched',box:[.2,.2,.3,.4],quality:{brightness:100,detection_score:.98}};
  assert.equal(size.next(0),1920);
  size.observe({faces:[face]},video);
  assert.equal(size.next(200),960);
  size.observe({faces:[{...face,box:[.1,.1,.5,.6]}]},video);
  assert.equal(size.next(300),640);
  assert.equal(size.next(500),1920);
  for(const faces of [[],[face,{...face,status:'unknown'}],[{...face,status:'unknown'}],[{...face,box:[0,0,.1,.1]}],
    [{...face,quality:{brightness:25,detection_score:.99}}]]){
    size.observe({faces},video);
    assert.equal(size.next(600),1920);
  }
});

test('slow empty attendance scans alternate compact searches with full-resolution checks',()=>{
  const size=scheduling().captureSize(), video={videoWidth:1920,videoHeight:1080};
  const empty={faces:[],code:'no_face',processing_ms:100};
  assert.equal(size.next(0),1920);
  size.observe(empty,video,1920);
  assert.equal(size.next(100),960);
  size.observe({...empty,processing_ms:15},video,960);
  assert.equal(size.next(300),960);
  assert.equal(size.next(500),1920);
  size.observe({...empty,faces:[{status:'adjust',code:'too_small'}]},video,960);
  assert.equal(size.next(510),1920);
  size.observe({...empty,processing_ms:150},video,1920,3);
  assert.equal(size.next(530),1920);
});

test('rapid check-in tries one compact capture after a moderately slow empty scan',()=>{
  const size=scheduling().captureSize(true), video={videoWidth:1920,videoHeight:1080};
  const empty={faces:[],code:'no_face',processing_ms:60};
  assert.equal(size.next(0),1920);
  size.observe(empty,video,1920,2);
  assert.equal(size.next(40),960);
  assert.equal(size.next(57),1920);
  size.observe(empty,video,960,2);
  assert.equal(size.next(80),1920);
  size.observe(empty,video,1920,3);
  assert.equal(size.next(100),1920);
});


test('group capture uses the smallest face and restores full detail if anyone needs it',()=>{
  const size=scheduling().captureSize(), video={videoWidth:1920,videoHeight:1080};
  const near={status:'matched',box:[0,0,.5,.6],quality:{brightness:100,detection_score:.98}};
  const far={...near,box:[.5,.2,.25,.3]};
  size.next(0);
  size.observe({faces:[near,far]},video);
  assert.equal(size.next(200),960);
  size.observe({faces:[near,{...far,quality:{brightness:30,detection_score:.99}}]},video);
  assert.equal(size.next(210),1920);
});

test('a distant or blurred walk-by and its provisional match request full-detail captures',()=>{
  const settings=scheduling().captureSize(), video={videoWidth:1920,videoHeight:1080};
  settings.next(0);
  for(const face of [
    {status:'adjust',code:'too_small'}, {status:'adjust',code:'blurry'},
    {status:'matched',box:[0,0,.5,.6],quality:{brightness:90,detection_score:.98},
     attendance:{status:'confirming',confirmations:1}},
  ]){
    settings.observe({faces:[face]},video);
    assert.equal(settings.next(100),1920);
    assert.equal(settings.jpegQuality(),.9);
  }
  settings.observe({faces:[],code:'no_face'},video);
  assert.equal(settings.jpegQuality(),.78);
});

test('a sharp large provisional face can confirm at compact resolution',()=>{
  const size=scheduling().captureSize(), video={videoWidth:1920,videoHeight:1080};
  size.next(0);
  const face={status:'matched',box:[0,0,.5,.6],similarity:.85,
    attendance:{status:'confirming'},quality:{brightness:100,detection_score:.98,sharpness:48}};
  size.observe({faces:[face]},video);
  assert.equal(size.next(100),640);
  size.observe({faces:[{...face,similarity:.72}]},video);
  assert.equal(size.next(110),1920);
});

test('large slow captures switch to one worker while compact captures stay native', async () => {
  let now = 0, worker, request, terminated = false;
  class Encoder {
    constructor() { worker = this; }
    postMessage(job, transfer) { request = job; assert.deepEqual([...transfer], [bitmap]); }
    terminate() { terminated = true; }
  }
  const video = {}, bitmap = {};
  let broken = false;
  const scan = scheduling({Worker:Encoder, Promise, performance:{now:() => now},
    createImageBitmap(source) {
      assert.equal(source, video);
      if (broken) throw new Error('snapshot unavailable');
      return Promise.resolve(bitmap);
    }});
  const controller = new AbortController();
  const encode = scan.adaptiveJpeg(controller.signal);
  const capture = (width = 1920) => encode(video, width, 540, .78, () => Promise.resolve('native'));
  const slow = capture();
  now = 50;
  assert.equal(await slow, 'native');
  assert.equal(await capture(960), 'native');
  assert.equal(worker, undefined);
  assert.equal(await capture(), 'native');
  worker.onmessage({data:{ready:true}});
  const accelerated = capture();
  await Promise.resolve();
  assert.deepEqual({...request}, {bitmap, width:1920, height:540, quality:.78});
  assert.equal(await capture(), 'native');
  worker.onmessage({data:{jpeg:'worker'}});
  assert.equal(await accelerated, 'worker');
  broken = true;
  assert.equal(await capture(), undefined);
  assert.equal(terminated, true);
  assert.equal(await capture(), 'native');
  controller.abort();
});

test('an expensive empty HD scan uses small probes and immediately restores detail on local motion', () => {
  const video = {videoWidth:1920, videoHeight:1080};
  let pixels = new Uint8ClampedArray(96*54*4), reads = 0;
  const context = {drawImage() {}, getImageData() { reads++; return {data:pixels.slice()}; }};
  const settings = scheduling({document:{createElement:() => ({getContext:() => context})}}).captureSize(true);
  const empty = {code:'no_face', faces:[], processing_ms:40};
  settings.observe(empty, video, 1920);
  assert.equal(settings.next(0,video),1920);
  assert.equal(settings.next(17,video),512);
  assert.equal(settings.stillEmpty,true);
  assert.equal(settings.next(101,video),1920);
  assert.equal(settings.stillEmpty,true);
  assert.equal(settings.jpegQuality(),.56);
  for (let x=0;x<4;x++) pixels[(317+x)*4] = 13;
  assert.equal(settings.next(118,video),1920);
  assert.equal(settings.watchingEntry(119),false);
  assert.equal(settings.stillEmpty,false);
  const atMotion = reads;
  assert.equal(settings.next(135,video),1920);
  assert.equal(reads,atMotion);
  assert.equal(settings.next(205,video),512);
  settings.observe({code:'quality',faces:[{code:'blurry'}]},video,512);
  assert.equal(settings.next(220,video),1920);
  assert.equal(settings.jpegQuality(),.9);
  settings.observe(empty,video,1920);
  assert.equal(settings.next(240,video),1920);
  settings.reset();
  assert.equal(settings.next(257,video),1920);
});

test('dim motion triggers on a local patch while scattered noise and exposure flicker stay idle', () => {
  const width = 96, pixels = new Uint8ClampedArray(width * 54 * 4);
  const context = {drawImage() {}, getImageData:() => ({data:pixels.slice()})};
  const video = {videoWidth:1920, videoHeight:1080};
  for (const direction of [-1, 1]) {
    pixels.fill(30);
    const size = scheduling({document:{createElement:() => ({getContext:() => context})}}).captureSize(true);
    size.observe({code:'no_face', faces:[], processing_ms:75}, video, 1920);
    size.next(0, video);
    pixels.fill(35);
    assert.equal(size.next(17, video), 512);
    for (let i = 0; i < 12; i++) pixels[(width + i * 11) * 4 + 1] += direction * 5;
    assert.equal(size.next(34, video), 512);
    for (let y = 8; y < 10; y++) {
      for (let x = 24; x < 27; x++) pixels[(y * width + x) * 4 + 1] += direction * 5;
    }
    assert.equal(size.next(51, video), 1920);
    assert.equal(size.enteredScene, true);
  }
});

test('a faint patch needs more contrast when the dim scene is noisy', () => {
  const width = 96, pixels = new Uint8ClampedArray(width * 54 * 4);
  const context = {drawImage() {}, getImageData:() => ({data:pixels.slice()})};
  const video = {videoWidth:1920, videoHeight:1080};
  for (const noisy of [true, false]) {
    pixels.fill(30);
    const size = scheduling({document:{createElement:() => ({getContext:() => context})}}).captureSize(true);
    size.observe({code:'no_face', faces:[], processing_ms:75}, video, 1920);
    size.next(0, video);
    if (noisy) {
      for (let i = 1; i < pixels.length; i += 4) pixels[i] += (i % 8 === 1 ? -2 : 2);
    }
    for (let y = 8; y < 10; y++) {
      for (let x = 24; x < 27; x++) pixels[(y * width + x) * 4 + 1] = 33;
    }
    assert.equal(size.next(17, video), noisy ? 512 : 1920);
    assert.equal(size.enteredScene, !noisy);
  }
});

test('direct camera capture holds the newest frame and releases the clone when stopped', async () => {
  let release, notifications = 0, now = 0, stopped = 0, unlocked = 0;
  const clone = {stop() { stopped++; }};
  const track = {clone:() => clone};
  const reader = {
    read:() => new Promise(resolve => { release = resolve; }),
    async cancel() { release({done:true}); },
    releaseLock() { unlocked++; },
  };
  class Processor {
    constructor(options) {
      assert.equal(options.track,clone);
      assert.equal(options.maxBufferSize,1);
      this.readable = {getReader:() => reader};
    }
  }
  const scan = scheduling({MediaStreamTrackProcessor:Processor, performance:{now:() => now}});
  const controller = new AbortController();
  const camera = scan.cameraFrames(track, controller.signal, () => { notifications++; });
  const closed = [];
  const frame = id => ({timestamp:id, close:() => closed.push(id)});
  assert.equal(camera.current(now),null);
  const first = frame(100), second = frame(200);
  release({value:first}); await new Promise(setImmediate);
  assert.equal(camera.current(now),first);
  now = 100;
  assert.equal(camera.current(now),null);
  release({value:second}); await new Promise(setImmediate);
  assert.equal(camera.current(now),second);
  assert.deepEqual(closed,[100]);
  controller.abort(); await new Promise(setImmediate);
  assert.equal(camera.current(now),null);
  assert.deepEqual(closed,[100,200]);
  assert.equal(notifications,2);
  assert.equal(stopped,1);
  assert.equal(unlocked,1);
});

test('a short entry stays buffered through a long scan and expires with the other camera frames', () => {
  const buffer = scheduling().faceBuffer();
  for (let time=0; time<=340; time+=17) buffer.push({capturedAt:time, enteredScene:time===34});
  const remaining = [];
  for (let frame; (frame = buffer.take(340)); ) remaining.push(frame.capturedAt);
  assert.deepEqual(remaining,[34,68,323,340]);
  buffer.push({capturedAt:350,enteredScene:true});
  buffer.push({capturedAt:1851});
  assert.equal(buffer.take(1851).capturedAt,1851);
});

test('a second exposure survives a busy scanner after the initial frame is sent', () => {
  const buffer = scheduling().faceBuffer();
  buffer.push({capturedAt:0, enteredScene:true});
  assert.equal(buffer.take(0).capturedAt,0);
  for (let time=17; time<=340; time+=17) {
    buffer.push({capturedAt:time, sampledStill:true, stillEmpty:true});
  }
  assert.equal(buffer.take(340,false,true).capturedAt,34);
  buffer.clear();
  buffer.push({capturedAt:500, enteredScene:true});
  buffer.clear();
  buffer.push({capturedAt:534});
  assert.equal(buffer.take(534).entryFollowup,undefined);
});

test('a slow first response cannot fill the rapid buffer with full-size idle frames', () => {
  const pixels = new Uint8ClampedArray(96*54*4);
  const context = {drawImage() {}, getImageData:() => ({data:pixels.slice()})};
  const settings = scheduling({document:{createElement:() => ({getContext:() => context})}}).captureSize(true);
  const video = {videoWidth:1280,videoHeight:720};
  assert.equal(settings.next(0,video),1920);
  assert.equal(settings.next(17,video),1920);
  assert.equal(settings.next(34,video),512);
  pixels.fill(20,0,16);
  assert.equal(settings.next(51,video),1920);
  assert.equal(settings.enteredScene,true);
  settings.observe({faces:[],code:'no_face',processing_ms:12},video,1920);
  assert.equal(settings.next(160,video),1920);
});

test('unavailable direct capture releases its clone and retains the video scan path', () => {
  let stopped = 0;
  class UnsupportedProcessor { constructor() { throw new Error('unsupported track'); } }
  const scan = scheduling({MediaStreamTrackProcessor:UnsupportedProcessor});
  const track = {clone:() => ({stop() { stopped++; }})};
  assert.equal(scan.cameraFrames(track, new AbortController().signal, () => {}),null);
  assert.equal(stopped,1);
});

test('an unavailable pixel sampler returns to the original camera resolution schedule', () => {
  let attempts = 0;
  const scan = scheduling({document:{createElement() { attempts++; throw new Error('no canvas'); }}});
  const settings = scan.captureSize(true), video = {videoWidth:1280,videoHeight:720};
  settings.next(0,video);
  settings.observe({code:'no_face',faces:[],processing_ms:40},video,1920);
  assert.equal(settings.next(40,video),960);
  assert.equal(settings.next(57,video),1920);
  assert.equal(attempts,1);
});

test('an expensive HD search spaces idle sweeps but motion still triggers HD', () => {
  const pixels = new Uint8ClampedArray(96*54*4);
  const context = {drawImage() {}, getImageData:() => ({data:pixels.slice()})};
  const settings = scheduling({document:{createElement:() => ({getContext:() => context})}}).captureSize(true);
  const video = {videoWidth:1920,videoHeight:1080};
  settings.observe({code:'no_face',faces:[],processing_ms:120},video,1920);
  assert.equal(settings.next(0,video),1920);
  assert.equal(settings.next(120,video),512);
  assert.equal(settings.next(250,video),1920);
  pixels.fill(30,0,16);
  assert.equal(settings.next(270,video),1920);
  assert.equal(settings.enteredScene,true);
});

test('a large bright entry gets a smaller first upload and a full-detail follow-up', () => {
  const pixels = new Uint8ClampedArray(96 * 54 * 4);
  const context = {drawImage() {}, getImageData:() => ({data:pixels.slice()})};
  const video = {videoWidth:1920,videoHeight:1080};
  for (const [brightness, expected] of [[140, 1280], [40, 1920]]) {
    pixels.fill(0);
    const size = scheduling({document:{createElement:() => ({getContext:() => context})}}).captureSize(true);
    size.observe({code:'no_face',faces:[],processing_ms:120}, video, 1920);
    size.next(0, video);
    pixels.fill(brightness, 0, 500 * 4);
    assert.equal(size.next(17, video), expected);
    assert.equal(size.enteredScene, true);
    assert.equal(size.jpegQuality(), .56);
    assert.equal(size.next(34, video), 1920);
    assert.equal(size.jpegQuality(), .78);
  }
});

test('direct encoding transfers a clone and falls back on a rejected transfer', async () => {
  let worker, transferred, native = 0, closed = 0, rejectTransfer = false;
  class CameraFrame {
    clone() { return {close() { closed++; }}; }
  }
  class Encoder {
    constructor() { worker = this; }
    postMessage(job, transfer) {
      assert.equal(job.bitmap, transfer[0]);
      if (rejectTransfer) throw new Error('transfer unavailable');
      transferred = job.bitmap;
    }
    terminate() {}
  }
  const scan = scheduling({Worker:Encoder, VideoFrame:CameraFrame, Promise,
    performance:{now:() => 50}, createImageBitmap() { throw new Error('unnecessary conversion'); }});
  const controller = new AbortController();
  const encode = scan.adaptiveJpeg(controller.signal);
  const original = new CameraFrame();
  const capture = () => encode(original,1920,1080,.78,() => Promise.resolve(++native));
  assert.equal(await capture(),1);
  worker.onmessage({data:{ready:true}});
  const next = capture();
  assert.ok(transferred && transferred !== original);
  worker.onmessage({data:{jpeg:'encoded'}});
  assert.equal(await next,'encoded');
  rejectTransfer = true;
  assert.equal(await capture(),2);
  assert.equal(closed,1);
  controller.abort();
});

test('a new walk-by skips queued empty probes and keeps earlier face evidence', () => {
  const buffer=scheduling().faceBuffer();
  buffer.push({capturedAt:1,stillEmpty:true});
  buffer.push({capturedAt:2,enteredScene:true});
  buffer.push({capturedAt:3,stillEmpty:true});
  buffer.push({capturedAt:4,enteredScene:true});
  assert.equal(buffer.take(5).capturedAt,2);
  assert.equal(buffer.take(5).capturedAt,3);
  buffer.clear();
  buffer.accept([{status:'matched',person:{id:4},attendance:{status:'confirming'}}],5);
  buffer.push({capturedAt:6,stillEmpty:true});
  buffer.push({capturedAt:7,enteredScene:true});
  assert.equal(buffer.take(8).capturedAt,6);
});

test('slow transfers space empty sweeps and preserve full detail on entry', () => {
  const pixels = new Uint8ClampedArray(96*54*4);
  const context = {drawImage() {}, getImageData:() => ({data:pixels.slice()})};
  const scan = scheduling({document:{createElement:() => ({getContext:() => context})}});
  const budget = scan.uploadBudget(), settings = scan.captureSize(true);
  const video = {videoWidth:1920,videoHeight:1080};
  budget.observe(65,[{size:100000}]);
  assert.equal(budget.constrained,true);
  settings.observe({code:'no_face',faces:[],processing_ms:12},video,1920,1,budget.constrained);
  const next = now => settings.next(now,video,null,budget.constrained);
  assert.equal(next(0),1920);
  assert.equal(next(110),512);
  assert.equal(next(250),1920);
  assert.equal(settings.stillEmpty,true);
  pixels.fill(30,0,16);
  assert.equal(next(267),1920);
  assert.equal(settings.enteredScene,true);
  assert.equal(settings.stillEmpty,false);
  budget.observe(2,[{size:100000}]);
  assert.equal(budget.constrained,false);
});

test('a buffered empty frame covers only recent probes of equal or lower detail', () => {
  const buffer=scheduling().faceBuffer();
  buffer.push({capturedAt:100,stillEmpty:true,maxSide:512});
  assert.equal(buffer.hasRecentIdle(110,1920),false);
  assert.equal(buffer.hasRecentIdle(110,512),true);
  assert.equal(buffer.hasRecentIdle(350,512),false);
  buffer.push({capturedAt:360,enteredScene:true,maxSide:1920});
  assert.equal(buffer.hasRecentIdle(370,512),false);
});

test('fresh idle uploads preserve the first motion frame and established confirmation order', () => {
  const buffer = scheduling().faceBuffer();
  const still = capturedAt => ({capturedAt, sampledStill:true});
  buffer.push(still(1));
  buffer.push(still(2));
  assert.equal(buffer.take(3, false, true).capturedAt, 2);
  assert.equal(buffer.take(3), null);

  buffer.push(still(4));
  buffer.push({capturedAt:5, enteredScene:true});
  buffer.push(still(6));
  assert.equal(buffer.take(7, false, true).capturedAt, 5);
  assert.equal(buffer.take(7).capturedAt, 6);

  buffer.accept([{status:'matched', person:{id:1}, attendance:{status:'confirming'}}], 8);
  buffer.push(still(9));
  buffer.push(still(10));
  assert.equal(buffer.take(11, false, true).capturedAt, 9);
});
