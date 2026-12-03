'use strict';
let canvas, context;
try {
  canvas = new OffscreenCanvas(1, 1);
  context = canvas.getContext('2d', {alpha:false, willReadFrequently:true});
  postMessage(context ? {ready:true} : null);
} catch (error) { postMessage(null); }

onmessage = async ({data:{bitmap, width, height, quality}}) => {
  try {
    if (canvas.width !== width || canvas.height !== height) {
      canvas.width = width;
      canvas.height = height;
    }
    context.drawImage(bitmap, 0, 0, width, height);
  } catch (error) { postMessage(null); return; }
  finally { bitmap.close(); }
  try { postMessage({jpeg:await canvas.convertToBlob({type:'image/jpeg', quality})}); }
  catch (error) { postMessage(null); }
};
