'use strict';
window.IdentiqScan = (() => {
  let sample = null;
  function delay(data, attendance, frameElapsedMs, followsCamera = false) {
    const visible = data.face_count > 0 || !!data.box;
    const elapsed = Number.isFinite(frameElapsedMs) ? Math.max(0, frameElapsedMs) : 0;
    if (!attendance) return followsCamera ? 0 : Math.max(25, Math.ceil((visible ? 80 : 100) - elapsed));
    // Keep searching promptly when faces are visible but not yet recognizable.
    if (!visible || Array.isArray(data.faces) && !data.faces.some(face => face.status === 'matched'))
      return followsCamera ? 0 : Math.max(25, Math.ceil(100 - elapsed));
    const confirming = (data.faces || []).map(face => face.attendance)
      .filter(update => update?.status === 'confirming' && Number.isFinite(update.retry_after_ms));
    if (confirming.length && Number.isFinite(frameElapsedMs)) {
      // These hints are relative to the frame's capture time. Encoding,
      // transport and inference have already used part of that interval.
      const nextCapture = Math.min(...confirming.map(update => update.retry_after_ms));
      return Math.max(0, Math.min(1000, Math.ceil(nextCapture + (nextCapture < 40 ? 0 : 10) - frameElapsedMs)));
    }
    const hint = data.retry_after_ms;
    // Rapid scans already wait on a fresh video frame. A second timer after
    // a saved match or while tracking delays the next person's check-in.
    if (followsCamera && Number.isFinite(hint) && hint > 0 && hint < 40) return 0;
    // The next inference also consumes time before the server can count it.
    // Use the last processing duration as an estimate; the server still checks
    // frame freshness, spacing and all confirmations for every observation.
    const processing = (data.face_count > 0 || data.box) && Number.isFinite(data.processing_ms) ? Math.max(0,data.processing_ms) : 0;
    return Number.isFinite(hint) ? Math.max(40,Math.min(1000,Math.ceil(hint-processing))) : data.face_count ? 250 : 100;
  }
  function record(data, requestMs) {
    // Keep only diagnostic numbers; never retain the response, names or images.
    sample = {
      recorded_at:Date.now(),
      request_ms:Number.isFinite(requestMs) ? Math.max(0,Math.round(requestMs)) : null,
      processing_ms:Number.isFinite(data.processing_ms) ? Math.max(0,data.processing_ms) : null,
      upload_ms:Number.isFinite(data.upload_ms) ? Math.max(0,data.upload_ms) : null,
      face_count:Number.isFinite(data.face_count) ? Math.max(0,Math.floor(data.face_count)) : data.box ? 1 : 0,
    };
  }
  function uploadBudget() {
    let msPerByte = 0, constrained = false;
    const size = image => {
      if (Number.isFinite(image?.size)) return image.size;
      if (typeof image === 'string' && image.startsWith('data:image/jpeg;base64,'))
        return Math.floor((image.length - image.indexOf(',') - 1) * 3 / 4);
      return 0;
    };
    const bytes = images => images.reduce((total, image) => total + size(image), 0);
    return {
      observe(uploadMs, images) {
        const total = bytes(images);
        if (total > 0 && Number.isFinite(uploadMs) && uploadMs >= 0) {
          // Use body transfer time from larger frames. Renderer scheduling
          // and inference delays can be high even on a fast local connection.
          if (total / images.length >= 48000) constrained = uploadMs / images.length >= 50;
          const measured = uploadMs / total;
          msPerByte = msPerByte ? .5 * (msPerByte + measured) : measured;
        }
      },
      get constrained() { return constrained; },
      allows(queued, next) {
        const queuedBytes = bytes(queued), nextBytes = size(next);
        // Keep short uploads together. For a large oldest frame, avoid adding
        // a long upload unless the next image dominates the existing prefix.
        return size(queued[0]) * msPerByte < 30 || nextBytes > 1.5 * queuedBytes ||
          (queuedBytes + nextBytes) * msPerByte <= 80;
      },
    };
  }
  // References are shared across people: one scene is uploaded once, while
  // every provisional identity has its own bounded queue. Identity is always
  // rechecked by the server; a box or a queue key is never match evidence.
  function faceBuffer() {
    const queues=new Map();let warmup=[],targets=[];
    let entryAt = null;
    const isWalkbyFrame = frame => frame.enteredScene || frame.entryFollowup;
    const prune = (items, now) => {
      const fresh = items.filter(item => now - item.capturedAt <= 1500);
      if (fresh.length <= 4) return fresh;
      // The first changed frame may only show part of a face. Keep a second
      // exposure from the pass even after the doorway has emptied again.
      const early = fresh.slice(0, -2).filter(isWalkbyFrame);
      if (early.length >= 2) return [early[0], early[1], ...fresh.slice(-2)];
      const older = fresh.slice(0, -3);
      return [older.find(isWalkbyFrame) || older.at(-1), ...fresh.slice(-3)];
    };
    return {
      push(frame) {
        if (frame.enteredScene) entryAt = frame.capturedAt;
        else if (entryAt !== null && frame.capturedAt - entryAt >= 30) {
          frame.entryFollowup = frame.capturedAt - entryAt <= 120;
          entryAt = null;
        }
        // When someone enters, give their full scene priority over queued
        // compact views of the empty doorway. Preserve provisional evidence.
        if (frame.enteredScene && !targets.length) {
          while (warmup[0]?.stillEmpty && !warmup[0].entryFollowup) warmup.shift();
        }
        warmup=prune([...warmup,frame],frame.capturedAt);
        for(const id of targets)queues.set(id,prune([...(queues.get(id)||[]),frame],frame.capturedAt));
      },
      accept(faces,now) {
        targets=[...new Set(faces.filter(face=>face.status==='matched' && Number.isInteger(face.person?.id) &&
          ['confirming','tracking','present','checked_out'].includes(face.attendance?.status)).map(face=>face.person.id))].slice(0,20);
        for(const id of queues.keys())if(!targets.includes(id))queues.delete(id);
        for(const id of targets)queues.set(id,prune(queues.get(id)||warmup,now));
        warmup=prune(warmup,now);
        return targets.length>0;
      },
      take(now, readyOnly = false, preferRecentStill = false) {
        warmup=prune(warmup,now);
        let oldest = warmup[0] || null;
        if (preferRecentStill && !targets.length) {
          oldest = warmup.find(frame => isWalkbyFrame(frame) || !frame.sampledStill) || warmup.at(-1) || null;
        }
        for(const [id,items] of queues){
          const fresh=prune(items,now);queues.set(id,fresh);
          if(fresh.length && (!oldest || fresh[0].capturedAt<oldest.capturedAt))oldest=fresh[0];
        }
        if (readyOnly && oldest?.encoding) return null;
        if(oldest){
          for(const [id,items] of queues)queues.set(id,items.filter(item=>item.capturedAt>oldest.capturedAt));
          warmup=warmup.filter(item=>item.capturedAt>oldest.capturedAt);
        }
        return oldest;
      },
      hasRecentIdle(now, size) {
        return warmup.some(frame => frame.stillEmpty && frame.maxSide >= size && now - frame.capturedAt < 250);
      },
      readyEntry(now, remove = false) {
        if (targets.length) return null;
        warmup = prune(warmup, now);
        const entry = warmup.find(isWalkbyFrame);
        if (!entry?.image || entry.encoding) return null;
        if (remove) warmup = warmup.filter(frame => frame.capturedAt > entry.capturedAt);
        return entry;
      },
      has(now){return prune(warmup,now).length>0 || [...queues.values()].some(items=>prune(items,now).length>0);},
      clear(){queues.clear();warmup=[];targets=[];entryAt=null;},
    };
  }
  // Arm the callback at capture time so the camera and server can work in parallel.
  function frameClock(video, signal, onFrame) {
    if (typeof video.requestVideoFrameCallback !== 'function') return null;
    let callback = null, release = null, pending = null;
    function wake(mediaTime) {
      release?.(mediaTime);
      release = pending = null;
    }
    function reset() {
      if (callback !== null) video.cancelVideoFrameCallback(callback);
      callback = null;
      wake();
    }
    function schedule() {
      if (callback !== null || signal.aborted) return;
      callback = video.requestVideoFrameCallback((_now, metadata) => {
        callback = null;
        const mediaTime = metadata?.mediaTime;
        wake(mediaTime);
        if (onFrame && !signal.aborted) {
          onFrame(mediaTime);
          schedule();
        }
      });
    }
    function captured() {
      if (signal.aborted) return;
      pending ??= new Promise(resolve => { release = resolve; });
      schedule();
    }
    signal.addEventListener('abort', reset, {once:true});
    return { captured, ready: () => pending, buffered() {
      wake();
      captured();
    }, close() {
      signal.removeEventListener('abort', reset);
      reset();
    }};
  }
  // Keep one camera frame available before the video element presents it.
  // Readers on a cloned track can stop without affecting the staff preview.
  function cameraFrames(track, signal, notify) {
    if (signal.aborted || !track?.clone || typeof MediaStreamTrackProcessor !== 'function') return null;
    let clone, reader, latest, arrived = -Infinity, closed = false;
    function close() {
      if (closed) return;
      closed = true;
      latest?.close();
      latest = null;
      reader?.cancel().catch(() => {});
      clone?.stop();
    }
    try {
      clone = track.clone();
      reader = new MediaStreamTrackProcessor({track:clone, maxBufferSize:1}).readable.getReader();
    } catch (error) { close(); return null; }
    signal.addEventListener('abort', close, {once:true});
    async function read() {
      try {
        while (!closed) {
          const {value, done} = await reader.read();
          if (done) break;
          if (closed) { value.close(); break; }
          if (!Number.isFinite(value.timestamp) || latest && value.timestamp === latest.timestamp) {
            value.close();
            continue;
          }
          latest?.close();
          latest = value;
          arrived = performance.now();
          notify();
        }
      } catch (error) {
        // The video-element clock continues if direct camera delivery stops.
      } finally {
        signal.removeEventListener('abort', close);
        close();
        reader.releaseLock();
      }
    }
    read();
    return {current:now => now - arrived < 70 ? latest : null, get arrivedAt() { return arrived; }};
  }
  const SCENE_WIDTH = 96;
  // Look for a local change across three columns in two adjacent rows.
  // Subtract the scene-wide shift so exposure flicker alone does not trigger it.
  function hasDimMotion(pixels, reference) {
    const stride = SCENE_WIDTH * 4;
    // Sample the green channel across the thumbnail before doing the dark-room check.
    let total = 0, samples = 0;
    for (let i = 1; i < pixels.length; i += 53 * 4) {
      total += pixels[i];
      samples++;
    }
    if (total >= samples * 80) return false;

    let signedChange = 0, absoluteChange = 0, changedPixels = 0;
    for (let green = 1; green < pixels.length; green += 4) {
      const delta = pixels[green] - reference[green];
      signedChange += delta;
      absoluteChange += Math.abs(delta);
      if (pixels[green] < 80 && Math.abs(delta) >= 3) changedPixels++;
    }
    if (changedPixels < 4) return false;
    const pixelCount = pixels.length / 4;
    const exposureShift = Math.round(signedChange / pixelCount);
    // Six neighboring samples must shift by an average of three levels
    // in a quiet scene or four when the background is already fluctuating.
    const minimumSum = absoluteChange < pixelCount ? 18 : 24;
    for (let start = stride; start < pixels.length; start += stride) {
      let previous = 0, older = 0;
      for (let green = start + 1; green < start + stride; green += 4) {
        const above = green - stride;
        const dim = pixels[green] < 80 && pixels[above] < 80;
        const bottomDelta = pixels[green] - reference[green] - exposureShift;
        const topDelta = pixels[above] - reference[above] - exposureShift;
        const column = dim && bottomDelta * topDelta > 0 ? bottomDelta + topDelta : 0;
        const sum = older + previous + column;
        if ((sum >= minimumSum && older > 0 && previous > 0 && column > 0) ||
            (sum <= -minimumSum && older < 0 && previous < 0 && column < 0)) return true;
        older = previous;
        previous = column;
      }
    }
    return false;
  }
  // Compare a small image of the scene before choosing the next JPEG size.
  // The server still runs face detection and matching on each submitted frame.
  function sceneSampler() {
    let context, reference, disabled = false;
    return (video, measureEntry = false) => {
      if (disabled) return null;
      try {
        if (!context) {
          const canvas = document.createElement('canvas');
          canvas.width = SCENE_WIDTH;
          canvas.height = 54;
          context = canvas.getContext('2d', {willReadFrequently:true});
        }
        context.drawImage(video, 0, 0, SCENE_WIDTH, 54);
        const pixels = context.getImageData(0, 0, SCENE_WIDTH, 54).data;
        if (reference) {
          let changed = 0, light = 0;
          for (let i = 0; i < pixels.length; i += 4) {
            const difference = Math.max(Math.abs(pixels[i] - reference[i]),
              Math.abs(pixels[i+1] - reference[i+1]), Math.abs(pixels[i+2] - reference[i+2]));
            if (difference < 12) continue;
            changed++;
            if (measureEntry) light += pixels[i] + 2 * pixels[i + 1] + pixels[i + 2];
            if (changed === 4 && !measureEntry) {
              reference = pixels;
              return 'motion';
            }
          }
          if (changed >= 4) {
            reference = pixels;
            // A large, well-lit change can use a faster first upload. Small
            // or dim entrants need the original pixels on their first frame.
            return changed >= pixels.length / 48 && light >= changed * 4 * 80 ? 'large-bright' : 'motion';
          }
          // On a dark surface a moving face can shift several neighboring
          // samples together without crossing the single-pixel threshold.
          if (hasDimMotion(pixels, reference)) {
            reference = pixels;
            return 'motion';
          }
          return 'still';
        }
        reference = pixels;
        return 'first';
      } catch (error) {
        disabled = true;
        return null;
      }
    };
  }
  function captureSize(rapidCheckIn = false) {
    let sampleScene = null, fullUntil = -Infinity, enteredScene = false, stillEmpty = false;
    let firstCaptureAt = null, awaitingFirst = rapidCheckIn, sampledStill = false;
    let size = 1920, lastFull = -Infinity, slowFullScan = false, needsDetail = false, quickProbe = false;
    return {
      observe(result, video, submittedSize, frameCount = 1, constrained = false) {
        const msPerFrame = result.processing_ms / frameCount;
        if (awaitingFirst && !constrained && !(msPerFrame >= 25)) sampleScene = null;
        awaitingFirst = false;
        size = 1920;
        quickProbe = false;
        if (result.code !== 'no_face' || result.faces?.length !== 0) {
          sampleScene = null;
          fullUntil = -Infinity;
        } else if (rapidCheckIn && submittedSize === 1920 && (msPerFrame >= 25 || constrained)) {
          sampleScene ??= sceneSampler();
        }
        const faces = result.faces || [result];
        needsDetail = faces.some(face => (face.attendance?.status === 'confirming' && !(face.quality?.sharpness >= 24 && face.similarity >= .8)) ||
          ['too_small', 'blurry', 'low_light', 'uncertain_detection'].includes(face.code));
        if (needsDetail) return;
        if (submittedSize === 1920 && Number.isFinite(result.processing_ms))
          slowFullScan = msPerFrame >= 80;
        if (slowFullScan && result.code === 'no_face' && faces.length === 0) {
          size = 960;
          return;
        }
        if (rapidCheckIn && submittedSize === 1920 && result.code === 'no_face' &&
            msPerFrame >= 25) {
          quickProbe = true;
        }
        if (!faces.length) return;
        let pixels = Infinity;
        for (const face of faces) {
          if (face.status !== 'matched' || !face.box ||
              !(face.quality?.brightness >= 55 && face.quality?.detection_score >= .9)) return;
          pixels = Math.min(pixels, face.box[2] * video.videoWidth, face.box[3] * video.videoHeight);
        }
        const side = Math.max(video.videoWidth, video.videoHeight);
        for (const candidate of [640, 960]) {
          if (pixels * Math.min(1, candidate / side) >= 150) {
            size = candidate;
            break;
          }
        }
      },
      next(now, video, cameraFrame, constrained = false) {
        enteredScene = stillEmpty = false;
        sampledStill = false;
        const canSample = Math.max(video?.videoWidth || 0, video?.videoHeight || 0) > 512;
        // The first HD search can take several camera frames on a slower CPU.
        // Keep its full frame and avoid filling the entire pending queue with
        // copies of the same scene while waiting for the first answer.
        if (awaitingFirst && canSample && firstCaptureAt === null) {
          firstCaptureAt = now;
          sampleScene = sceneSampler();
          sampleScene(cameraFrame || video);
        }
        if (sampleScene && canSample && (!awaitingFirst || now - firstCaptureAt >= 32)) {
          if (now < fullUntil) {
            lastFull = now;
            return 1920;
          }
          const change = sampleScene(cameraFrame || video, !awaitingFirst);
          if (change !== null) {
            sampledStill = change === 'still';
            enteredScene = change === 'motion' || change === 'large-bright';
            if (enteredScene) fullUntil = now + 85;
            // At 512 pixels the server can search an idle frame in one YuNet pass.
            // On a busy CPU, let compact searches cover an unchanged scene
            // between full-resolution sweeps. Motion still requests HD immediately.
            // A scheduled full-resolution sweep still yields its place in the
            // upload queue to new motion when the last scan found nobody.
            stillEmpty = change === 'still' && !awaitingFirst;
            const sweepInterval = slowFullScan || constrained ? 250 : 100;
            if (change === 'still' && now - lastFull < sweepInterval) return 512;
            lastFull = now;
            return change === 'large-bright' ? 1280 : 1920;
          }
        }
        // Try one smaller search, then restore full detail even if another
        // video frame arrives before the smaller search has returned.
        if (quickProbe) {
          quickProbe = false;
          return 960;
        }
        if (size < 1920 && now - lastFull < 500) return size;
        lastFull = now;
        return 1920;
      },
      watchingEntry(now) { return !!sampleScene && !awaitingFirst && now >= fullUntil; },
      get sampledStill() { return sampledStill; },
      get stillEmpty() { return stillEmpty; },
      get enteredScene() { return enteredScene; },
      jpegQuality() {
        if (needsDetail) return .9;
        // Shorten the upload of idle probes and the first motion frame.
        // The next capture in the entry window uses normal camera quality.
        if (stillEmpty || enteredScene) return .56;
        return .78;
      },
      reset() {
        firstCaptureAt = null;
        awaitingFirst = rapidCheckIn;
        sampleScene = null;
        fullUntil = -Infinity;
        enteredScene = stillEmpty = false;
        size = 1920;
        slowFullScan = needsDetail = quickProbe = false;
      },
    };
  }
  function adaptiveJpeg(signal, minWorkerSide = 1280) {
    if (typeof Worker !== 'function' || typeof createImageBitmap !== 'function') return null;
    let worker, ready = false, disabled = false, finishJob, useWorkerUntil = 0;
    const nativeStarts = new Set();
    const disable = () => {
      disabled = true;
      worker?.terminate();
      finishJob?.(undefined);
      finishJob = null;
    };
    signal.addEventListener('abort', disable, {once:true});
    return (video, width, height, quality, nativeEncode) => {
      if (disabled || Math.max(width, height) < minWorkerSide) return nativeEncode();
      const started = performance.now();
      const oldestStart = nativeStarts.values().next().value;
      const directFrame = typeof VideoFrame === 'function' && video instanceof VideoFrame;
      if (directFrame || started < useWorkerUntil || started - oldestStart >= 32) {
        if (!worker) {
          try {
            worker = new Worker('/static/scan-encoder.js');
            worker.onerror = worker.onmessageerror = disable;
            worker.onmessage = ({data}) => {
              if (!data) { disable(); return; }
              if (data.ready) { ready = true; return; }
              finishJob?.(data.jpeg);
              finishJob = null;
            };
          } catch (error) { disable(); }
        }
        if (!disabled && ready && !finishJob) {
          return new Promise(resolve => {
            finishJob = resolve;
            const failed = () => {
              // A direct transfer fails synchronously while the camera still
              // owns the original frame. Capture that same frame natively.
              finishJob = null;
              disable();
              resolve(directFrame ? nativeEncode() : undefined);
            };
            const submit = bitmap => {
              if (disabled) { bitmap.close(); return; }
              try { worker.postMessage({bitmap, width, height, quality}, [bitmap]); }
              catch (error) { bitmap.close(); failed(); }
            };
            try {
              if (directFrame) submit(video.clone());
              else createImageBitmap(video).then(submit, failed);
            } catch (error) { failed(); }
          });
        }
      }
      const image = nativeEncode();
      if (!(image instanceof Promise)) return image;
      nativeStarts.add(started);
      return image.finally(() => {
        nativeStarts.delete(started);
        const ended = performance.now();
        if (ended - started >= 32) useWorkerUntil = ended + 1000;
      });
    };
  }
  return {delay, record, uploadBudget, faceBuffer, frameClock, captureSize, adaptiveJpeg, cameraFrames, last:() => sample ? {...sample} : null};
})();
