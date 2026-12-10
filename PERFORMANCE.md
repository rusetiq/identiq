## 11 December 2026: OpenVINO review fixes, Intel graphics, and rejected INT8

### Result

- **Fixes from the review of the OpenVINO change.** A frame with several faces
  no longer fails if OpenVINO stops working mid-frame: the CPU retry now runs one
  face at a time, as the CPU model requires, and a frame keeps the batched model
  it started with if another request falls back at the same moment. Infer
  requests are shared by all threads instead of being created again by every new
  server thread. Startup now checks every face of a 20-face batch, not only a
  batch of two, and keeps one-face OpenVINO if only batches differ. OpenVINO is
  only used if it is faster than onnxruntime on that computer. The detector
  check compares every raw OpenVINO output with OpenCV's run of the same model
  on a noise image; the earlier check used a frame without faces, so a wrong
  colour order or layout could have passed. `run.sh` no longer stops when no
  OpenVINO wheel exists for a Linux system.
- **Intel graphics, at full precision, by default.** If the PC has Intel
  graphics, ArcFace is first loaded on it in a separate process, so a faulty
  graphics driver cannot crash or hang the server. It must match the CPU model
  like the processor path and be at least 20% faster for one face and for a
  group of six; otherwise the processor is used. If graphics inference fails
  later, the app switches to the verified processor model.
  `IDENTIQ_INFERENCE_BACKEND=no-gpu` skips graphics.
- **Frames with several faces are hashed during inference.** Attendance hashes
  every decoded frame with SHA-256 to recognise repeated frames. A one-face frame
  already did this while ArcFace ran; a frame with several faces now does too,
  instead of before its batch. Processors without SHA instructions, such as
  10th-generation desktop Core i5s, hash in software. Under x86 emulation that
  took 5.2 ms at 1280×720 and 11.7 ms at 1920×1080, against 0.8 ms and 1.9 ms
  natively on the development Mac.
- **`scripts/benchmark_backends.py`** times ArcFace on every engine a computer
  offers and prints the one the app chooses. No Intel PC with graphics was
  available for this update, so the school PC should run it once.

### Where a frame's time goes

One-face attendance frame on the development Mac (Apple M5), median of 25 warm
runs, milliseconds:

| Frame | JPEG decode | Detection | Quality | Alignment | ArcFace | Matching | Frame hash | Total |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1280×720, CPU | 0.78 | 5.06 | 0.38 | 0.08 | 16.65 | 0.02 | 1.06 | 24.84 |
| 1920×1080, CPU | 1.79 | 6.81 | 0.66 | 0.09 | 17.48 | 0.02 | 2.46 | 29.60 |
| 1280×720, Core ML | 0.76 | 3.14 | 0.36 | 0.08 | 7.66 | 0.02 | 1.03 | 13.16 |

Almost all the time is spent inside the models, which already run in compiled
C++ (onnxruntime, Core ML or OpenVINO). The Python code around them (header
check, quality checks, alignment and matching) takes about 0.5 ms, so rewriting
the app in a compiled language such as Rust would save at most about 2% of a
frame.

### Rejected: 8-bit (INT8) ArcFace

INT8 is the usual way to make a model 2–4× faster on Intel processors, so it was
measured carefully. It was rejected because it lowers similarity scores enough
to cost about one in nine accepted matches at the app's 0.65 cutoff.

Method: ArcFace R50 was quantized with NNCF 2.19 (post-training, performance
preset, overflow protection on the first layer) using 300 LFW photos of people
who have only one LFW photo, so no genuine test pair was used for calibration.
All 13,233 LFW faces were detected and aligned once by the app's own code, and
the same crops were embedded by the full-precision model and by OpenVINO
2025.4.1's x86 INT8 kernels (AVX2, `u8` convolutions). No Intel PC was
available, so the x86 kernels ran under Rosetta 2 on the development Mac. Its
integer results are exact, but its timings are not representative and are not
reported. Metrics are those of `scripts/benchmark_recognition.py`.

| | Full precision | INT8 |
| --- | --- | --- |
| LFW / SLLFW 10-fold | 99.83 / 99.62 | 99.83 / 99.67 |
| Look-alike pairs accepted by the app rule | 0 of 3,000 | 0 of 3,000 |
| TAR @ FAR 1e-5 | 99.912 | 99.900 |
| Genuine pairs at or above 0.65 | **69.06%** | **60.06%** |
| 1:N correct / wrong-person / never-enrolled accepts | **2,007** / 1 / 6 | **1,790** / 1 / 6 |
| Cosine with the full-precision face pattern | – | median 0.983, lowest 0.810 |
| Largest score change | – | 0.147 |

INT8 added no false accepts, but scores of the same person fell: 26,868 genuine
pairs dropped below 0.65 and 2,501 rose above it. Correct 1:N accepts fell by
11%, so more walk-bys would need extra frames, which defeats the purpose. For
comparison, half precision on the Mac keeps a cosine of at least 0.9995.

Variants that keep parts of the network at full precision did not close the gap
(cosine with full precision on 20 faces, x86 kernels):

| Variant | Median | Lowest |
| --- | ---: | ---: |
| Every layer INT8 | 0.983 | 0.973 |
| Last layer at full precision | 0.983 | 0.974 |
| Residual additions and last layer at full precision | 0.989 | 0.980 |
| First and last layers at full precision | 0.983 | 0.975 |
| Asymmetric activations, overflow protection everywhere | 0.986 | 0.978 |
| Quantile activation ranges | 0.983 | 0.929 |

Asymmetric activations without overflow protection on every layer reached
0.990 with ideal arithmetic but 0.842 on the x86 kernels, because processors
without VNNI saturate 16-bit sums of 8-bit products.

### Other measurements

- **Running a rapid check-in burst's frames one at a time.** With rapid
  capture, a burst of two or three queued frames is processed concurrently and
  results stream back in capture order. A clear match can save on the first
  frame, so a prototype gave each frame's detection and matching the processor
  in turn. Medians of 13 packed 3-frame bursts at 1280×720 on the development
  Mac:

  | Inference | Frames | First result | All three |
  | --- | --- | ---: | ---: |
  | OpenVINO on the CPU (the PC path, ARM build) | together | 32 ms | 66 ms |
  | | one at a time | 25–27 ms | 67–74 ms |
  | onnxruntime on the CPU | together | 41 ms | 42 ms |
  | | one at a time | 22 ms | 61 ms |

  The first result arrives sooner, but the burst finishes later, which delays
  the camera's next request. The balance depends on the processor's core
  count, which the Mac cannot represent, so frames still run together. It is
  worth measuring on the school PC.
- **Under Rosetta 2, OpenVINO 2025.4's multithreaded x86 detector kernels
  returned different values on repeated runs** of the same input, with raw
  outputs up to 1.5 apart. They did not with one thread, on native Apple
  silicon, or for ArcFace. The OpenVINO change found the same detections on an
  Intel Xeon with OpenVINO 2026.5 (boxes within 0.0002 px over 495 frames), so
  this is most likely an emulation artifact. On a PC where it did happen, the
  startup check would most likely reject the affected frame sizes, which then
  use OpenCV's detector.

## 10 December 2026: OpenVINO on Windows and Linux PCs

### Result

On Intel and AMD PCs, ArcFace and YuNet now run on Intel's OpenVINO runtime
instead of onnxruntime and OpenCV. Results are unchanged: OpenVINO is forced to
full 32-bit precision, and startup compares it with the CPU model before using
it. Several faces in one frame now go through ArcFace in a single batch.

On the test machine a one-face check-in went from **111 ms to 37 ms** and a
frame with 6 faces from **417 ms to 142 ms**, about 3× faster.

### Method

Measured on 10 December 2026 on a 4-core Intel Xeon virtual machine (2.7 GHz,
Linux, Python 3.13, onnxruntime 1.32, OpenVINO 2026.5.1). No Windows PC was
available. Times are warm medians; frames are 1920×1080 JPEGs at quality 78
unless noted.

| Work | Before | After |
| --- | ---: | ---: |
| ArcFace, one face | 88 ms | 25 ms |
| Check-in, one face, 1280×720 (`scripts/benchmark_checkin.py`) | 111 ms | 37 ms |
| Check-in, one face, 1920×1080 | 116 ms | 50 ms |
| Attendance frame, 1 face, 1280×720 | 104 ms | 35 ms |
| Attendance frame, 1 small face (second detail pass) | 149 ms | 54 ms |
| Attendance frame, 2 faces | 159 ms | 66 ms |
| Attendance frame, 4 faces | 278 ms | 105 ms |
| Attendance frame, 6 faces | 417 ms | 142 ms |
| Attendance frame, 10 faces | 691 ms | 228 ms |
| Attendance frame, 20 faces | 1,311 ms | 433 ms |

- **Where the time went.** ArcFace was about 85% of a one-face frame. OpenVINO
  runs the same model about 3.5× faster on this processor. Its YuNet path also
  converts the camera image inside the model, which removes a 12 ms
  `blobFromImage` step at 1920×1080.
- **Batching.** One batched ArcFace call for 6 faces took 125 ms against 150 ms
  for 6 separate calls, with identical outputs. A one-face call is no slower.
- **Older processors.** With AVX-512 turned off to imitate a typical desktop
  Core i5, ArcFace took 37 ms per face on the same 4 cores.
- **Memory.** The face engine uses about 1 GB after warmup, against about
  0.5 GB before, mostly for the compiled models.

### Accuracy

- 495 one-face frames built from 9 photos at 3 sizes, 5 shifts and 3
  brightness levels: the same faces were found (boxes within 0.0002 px), and
  1,115 embeddings differed from onnxruntime by at most 0.0000007. Over 621,055
  face pairs the largest score change was 0.0000017.
- 90 group frames with 2 to 20 faces: every face got the same status, and 712
  batched embeddings differed by at most 0.0000007.
- The LFW benchmark in `scripts/benchmark_recognition.py` could not be run
  because its data host was unreachable from the test machine.

## 9 December 2026: recognition model benchmark and opt-in fast inference

### Result

ArcFace R50 (`buffalo_l`, the installed model) stays. None of the faster
public models tested was as accurate, especially on similar-looking faces, and
changing the model would also invalidate every stored embedding and require
everyone to re-enroll. Two speedups keep the model:

- **Default, unchanged results.** On Apple silicon, Core ML previously ran
  ArcFace as two partitions with two CPU round trips per face, because it
  rejects the graph's final `Flatten` and one-dimensional `BatchNormalization`.
  At startup the app now rewrites them as an equivalent `Reshape` and folds the
  inference-time normalization into the last `Gemm`, in memory only. Embeddings
  differ from the CPU by about 0.000001 at most, and no app decision changed on
  any test below. This saves about 3–4% per face; detection, which this does not
  change, is about half of a frame's work.
- **Opt-in fast mode: `IDENTIQ_INFERENCE_BACKEND=fast`.** On Apple silicon this
  runs a half-precision copy of the same model on the Neural Engine: **3.1×
  faster per face** (5.35 ms to 1.72 ms) and **28–41% less time per attendance
  frame**. Its accuracy is equal on every benchmark below, and it accepted no
  extra impostor or look-alike. Scores move by up to ±0.0065, so at exactly the
  0.65 cutoff about 0.14% of genuine single frames need another frame (details
  below). Startup compares it with the CPU. If the cosine similarity is below
  0.998, the app uses the default full-precision path instead. Other computers
  ignore this setting and keep CPU inference. Face detection always runs at full
  precision.

### Method

All measurements were taken on 9 December 2026 on the development Mac (Apple M5,
10 cores, onnxruntime 1.31, Core ML execution provider).

- **Data.** LFW: 13,233 photos of 5,749 people (`lfw.tgz`, MD5
  `a17d05bd522c52d84eca14327a23d494`). Tests used the official 6,000 LFW pairs
  and the 6,000 Similar-Looking LFW (SLLFW) pairs from
  `http://whdeng.cn/SLLFW/pair_SLLFW.txt` (SHA-256 `a1f4ffda…cd1408`). SLLFW's
  3,000 impostor pairs were chosen by people as look-alikes.
- **Detection and alignment.** Every photo was detected and aligned by the app's
  own YuNet and ArcFace alignment code, and all 13,233 faces were found. Every
  model received the same aligned crops, so detection cannot favour one model.
- **Large-scale checks.** Every same-person LFW pair (242,257) was compared
  against every different-person pair (87,307,271) to measure true accepts at
  fixed false-accept rates. An open-set 1:N test mirrors attendance: 4,909
  enrolled people, 3,435 probes of enrolled people and 4,889 probes of people
  who were never enrolled.
- **App rule.** Decisions use the app's own rule: similarity at least 0.65 and
  a lead of at least 0.12 over the next person.
- **End-to-end check.** For the app paths, every LFW photo was also placed in a
  1280×720 frame, JPEG-encoded and passed through `decode_frame`, Core ML YuNet
  (compact and detail passes), alignment and ArcFace.
- **Reproducing.** `scripts/benchmark_recognition.py` repeats the end-to-end
  check for the backend selected by `IDENTIQ_INFERENCE_BACKEND`. It downloads
  and verifies the public data outside the repository, and never reads the
  identity database. Use `--save` on one run and `--compare` on another to count
  threshold crossings between backends. Its 10-fold scores choose thresholds
  only from training folds, so its LFW figure is 99.83 rather than 99.85.

Recognition accuracy (%) and time per face (single face, warm, median of 200
runs; CPU uses the app's 5-thread setting):

| Model | Core ML | CPU | LFW | SLLFW look-alikes | TAR @ FAR 1e-4 | TAR @ FAR 1e-5 | 1:N rank-1 | 1:N open set, 1% false alarms |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **ArcFace R50 (installed)** | 5.35 ms | 14.9 ms | **99.85** | **99.72** | 99.943 | **99.903** | 99.27 | 99.10 |
| ArcFace R50, fast mode (fp16) | **1.72 ms** | – | **99.85** | **99.72** | 99.943 | **99.904** | 99.27 | 99.10 |
| ArcFace R100 (`antelopev2` glintr100) | 9.72 ms | 26.8 ms | 99.83 | **99.72** | **99.956** | 99.895 | **99.33** | **99.21** |
| EdgeFace-Base | 4.49 ms | 6.0 ms | **99.85** | 99.63 | 99.925 | 99.856 | 99.04 | 98.69 |
| EdgeFace-S (γ=0.5) | 3.80 ms | 3.8 ms | 99.70 | 99.00 | 99.857 | 99.618 | 98.81 | 96.83 |
| MobileFaceNet (`buffalo_s` w600k_mbf) | 1.21 ms | 2.5 ms | 99.60 | 99.08 | 99.796 | 99.276 | 98.87 | 96.65 |
| EdgeFace-XS (γ=0.6) | 2.30 ms | 2.9 ms | 99.50 | 98.87 | 99.645 | 99.013 | 98.20 | 93.62 |
| SFace (previous app model) | 8.73 ms | 4.4 ms | 99.32 | 98.13 | 99.339 | 97.716 | 97.44 | 92.14 |

LFW and SLLFW are 10-fold verification accuracy. TAR is the share of genuine
pairs accepted when the threshold allows that fraction of the 87 million
different-person pairs. EdgeFace checkpoints are the authors' published
weights, exported to ONNX for this test (outputs within 0.0000033 of PyTorch);
they are not installed by the app.

At the threshold that lets through 1 in 100,000 random impostors, R50 accepted
1 of 3,000 look-alike pairs. R100 and EdgeFace-Base accepted 3 each, and
EdgeFace-S accepted 5. R100 is within noise of R50 but 1.8× slower. Under the
app rule, R50 accepted **none** of the 3,000 look-alike pairs; the highest
look-alike score was 0.34. In the full LFW search, the different-person pairs
above 0.65 were almost all LFW label errors: duplicate photos under two names,
one person spelled two ways, and one known mislabelled photo. The exceptions
were two pairs of sisters, at 0.72 and 0.74. Close relatives and identical
twins can exceed the cutoff. If both are enrolled, the 0.12 lead requirement
reports the match as ambiguous instead of picking one; an unenrolled sibling of
an enrolled person can still match.

### Fast mode compared with the default

End-to-end in the same 1280×720 JPEG frames with all 13,233 LFW faces:

| | Default (full precision) | Fast mode (half precision) |
| --- | --- | --- |
| Median frame, decode to embedding | 8.65 ms | 5.14 ms |
| Saved check-in through Flask (`benchmark_checkin.py`, 20 runs) | 11.0 ms (was 11.6 ms) | 7.9 ms |
| LFW / SLLFW 10-fold | 99.85 / 99.62 | 99.85 / 99.63 |
| TAR @ FAR 1e-5 | 99.912 | 99.912 |
| Look-alike pairs accepted by the app rule | 0 of 3,000 | 0 of 3,000 |
| 1:N wrong-person / never-enrolled accepts by the app rule | 1 / 6 | 1 / 6 |
| Genuine pairs at or above 0.65 | 69.06% | 68.92% |

Every fast-mode face pattern had cosine similarity of at least 0.9995 with the
full-precision one. Existing enrollments were made at full precision, so the
mixed case was measured too: fast-mode probes against full-precision
enrollments, across all 175 million ordered LFW pairs. The largest score change
was 0.0065. No different-person pair rose to 0.65 or above, and one fell below
it. 607 same-person pairs rose above the cutoff and 1,062 fell below it, all
within 0.0065 of it. With the app rule, the same impostors were accepted, and
correct 1:N accepts fell from 2,007 to 2,004 of 3,435 probes (those faces need
another frame). When enrollments were also made in fast mode, the count was
1,998. Because the score change is not zero, fast mode is opt-in.

Core ML's older NeuralNetwork format also runs half precision on the Neural
Engine. It measured 1.93 ms per face with the same accuracy. Fast mode instead
converts the model's weights to half precision and uses the current ML Program
format. Letting Core ML choose any device for that model took 2.26 ms, and the
GPU alone took 3.77 ms, so fast mode requests the Neural Engine.

### Tried and rejected

- **Batching several faces into one Core ML call.** This took 3.6 ms per face
  for 8 faces, but every change in batch size recompiled the model: 100–400 ms
  at full precision and about 900 ms at half precision, even for a size used
  before. Separate fixed-size models would each keep another weight copy in
  memory and only help at three or more faces.
- **Half-precision YuNet.** This saved only 0.5–0.7 ms per pass and moved boxes
  and landmarks by up to 5 pixels, which would change face alignment.
- **Running the compact and detail detection passes concurrently.** This saved
  about 1 ms (5.9 to 5.0 ms) when both passes were needed. It wasted GPU time
  that concurrent burst frames could use when they were not.
- **Other Core ML options** (`CPUAndGPU`, `FastPrediction`, low-precision GPU
  accumulation) did not change full-precision speed. `CPUAndNeuralEngine` was
  2.4× slower, because the Neural Engine does not run full precision.

## 29 October 2026: per-person queues and repeated-input inference

Each provisional identity now has a four-frame queue. The queues share scene
images and upload each scene once; the server re-identifies every face instead
of trusting the queue's identity. Missing or ambiguous identities drop their
queues. The existing age, ordering and confirmation rules remain in force.

A bounded memory cache holds up to 80 SHA-256 hashes of exact aligned model
inputs and their validated embeddings for 1.5 seconds. It retains no camera
images or names. Changed inputs still run inference; quality, identity matching
and attendance checks always run. Returned arrays cannot mutate cached values.
Expired entries are removed on the next lookup, or when the process exits.

A local synthetic four-face CPU test measured 70.37 ms without reuse and 0.45 ms
with identical-input reuse (median of 15 warm runs, identical embeddings).
Detection was stubbed; this excludes detection, upload and matching. Core ML
was unavailable in the sandbox during this test. This is a duplicate-input
saving, not evidence of faster inference on new walking-face images. The normal
inference benchmark disables this cache to avoid inflated speedup reports.

# Performance and reliability update

## Walking confirmation buffer

Attendance scanning samples the camera approximately every 300 ms while an
inference is running. After a possible match, up to four recent frames are
processed in capture order. Frames older than 1.5 seconds are dropped before
submission, and the server rejects a frame if its reported buffer age is
invalid, it arrives out of capture order, or its reported age plus server work
exceeds three seconds. Requests remain sequential. Each frame independently
passes the existing quality, match, ambiguity, continuity and movement checks;
three distinct decoded images over at least 0.6 seconds are still required.

Capture age is reported by the camera device and is not proof that an image was
live. Duplicate detection hashes decoded pixels, so changing JPEG metadata
alone does not create another confirmation. This took a median 0.84 ms for a
synthetic 1280×720 frame over 30 runs on the development laptop. Delayed
offline frames are discarded rather than submitted as fresh attendance; brief
offline images in browser storage expire at the next queue cleanup.

## 29 October 2026: Apple silicon inference

On Apple silicon Macs with the Core ML execution provider, ArcFace now uses the
same model with hardware acceleration. At startup the app compares a synthetic
embedding with the CPU result and uses CPU inference if initialization or that
check fails. If accelerated inference fails or produces an invalid embedding,
the app retries on the CPU. Windows and other systems keep the existing CPU
path. Set `IDENTIQ_INFERENCE_BACKEND=cpu` before starting the server to use the
CPU explicitly.

Five alternating warm runs on the development Mac used the installed model and
synthetic 128-pixel crops. The time includes crop quality and alignment but
excludes face detection, network, database matching and the required attendance
confirmation period.

| Faces | CPU | Core ML | Speedup |
| --- | --- | --- | --- |
| 1 | 35.9 ms | 10.1 ms | 3.55× |
| 4 | 71.2 ms | 22.6 ms | 3.15× |
| 8 | 131.1 ms | 44.3 ms | 2.96× |
| 20 | 334.4 ms | 118.3 ms | 2.83× |

The largest normalized embedding difference across those samples was below
0.000001. This synthetic check does not establish real-world recognition
accuracy; evaluate genuine and impostor captures on each deployment. Matching
thresholds, quality limits and three-frame confirmation remain unchanged.
Initial compilation can take longer and stores about 333 MB of compiled model
files under `data/coreml-cache`; the cache contains model weights, not camera
frames or enrolled identity data.

## 28 October 2026

Group recognition now runs up to four independent ArcFace inferences concurrently
through the existing CPU session, capped by the machine's CPU count. Each inference
still uses one internal thread. Quality rejection runs first, detection order is
preserved when jobs finish out of order, and the engine finishes all jobs for one
frame before releasing its lock. Single-face inference uses the direct path.

Five alternating warm runs on the development laptop measured these medians using
the installed ArcFace model and synthetic crops:

| Faces | Serial | Parallel | Speedup |
| --- | --- | --- | --- |
| 1 | 35.18 ms | 35.22 ms | 1.00× |
| 4 | 140.99 ms | 68.50 ms | 2.06× |
| 8 | 279.68 ms | 123.37 ms | 2.27× |
| 20 | 703.42 ms | 303.79 ms | 2.32× |

Normalized embeddings were identical in these runs. This measures quality checks,
alignment and inference, excluding detection, matching, camera capture and Wi-Fi.
School hardware and real-world recognition performance still require measurement.
Reproduce with `.venv/bin/python scripts/benchmark_inference.py --runs 5`; it never
opens the identity database or camera.

Ordinary recognition waits 150 ms between visible-face requests instead of
650 ms. Attendance scheduling accounts for the previous inference duration when
estimating when to send the next frame, with a 40 ms minimum delay and slower
empty-scene polling. The later walking confirmation buffer described above
supersedes the previous capture-on-request behavior. Server-side frame freshness,
quality, similarity, ambiguity, spacing and three-frame confirmation checks remain
authoritative. Restart the server and refresh camera pages to load these changes.

## 22 October 2026

A disposable benchmark with 1,000 synthetic identities, 5,000 embeddings and 20 queries per frame measured a median **3.289 ms** for the full candidate ranking versus **0.417 ms** for exact top-two selection across 40 alternating runs on the development laptop (7.89× for this matching stage). The top two IDs and scores were identical. Candidate objects allocated per frame fell from 20,000 to 40. This excludes camera capture, Wi-Fi, face detection and embedding inference; it is not an end-to-end speed or school-PC accuracy measurement.

Reproduce with `.venv/bin/python scripts/benchmark_matching.py --identities 1000 --faces 20 --runs 40`. It creates and removes its own synthetic database and does not read school records.

- Every identity is still scored. Recognition retains the exact global winner and runner-up without sorting/materializing the entire directory; selected-person verification and enrollment retain their full candidate checks.
- Attendance applies the existing quality cutoffs before running ArcFace. Small, blurred or weakly detected faces retain their adjustment messages and landmarks, without spending embedding/matching work on rejected faces. The same cutoffs remain enforced at the attendance write boundary.
- The server supplies the next useful scan delay. The tablet waits for confirmation timing instead of submitting bursts that cannot count, and empty or unusable scenes use a slower cadence. Requests remain sequential, with a bounded client fallback.
- A group loads its matching roster records with one query instead of one per face. Already checked-in students refresh last-seen at most once every five seconds; actual check-in/out timestamps and new movements are written immediately.
- Connection check now includes the last camera request round trip, server scan processing time, face count and sample time. The ordinary reachability check remains separate. Diagnostic samples retain only numbers and a timestamp, with no identity, image or face pattern.

The 0.65 similarity threshold, 0.12 runner-up margin, three-frame confirmation, minimum confirmation duration, continuity, stale-frame and manual-correction safeguards remain in force. The 0.65 cutoff is temporary and uncalibrated; real tablet recognition accuracy still needs deployment-specific validation.

Validation for this update: 174 Python checks and 22 JavaScript checks passed, including tied candidate scores, selected-person claims, group query counts, early quality rejection, three-frame pacing, last-seen refreshes and diagnostic privacy. These use synthetic inputs and controlled inference, not a field accuracy benchmark.

## Weak-connection delivery update

The 13 first-party CSS/JavaScript assets measured 132,379 bytes before compression and 39,062 bytes with startup gzip compression, about 70.5% smaller in aggregate (sizes vary with later changes). Versioned public assets can be reused without redownloading, and HTML includes its own stylesheet with a matching CSP hash. HTML is gzip-compressed when accepted while remaining `no-store`; private APIs and records are not cached.

Shared preview traffic is reduced independently of recognition image quality: normal previews use 480 pixels/up to 2 FPS, constrained previews 360 pixels/up to 1 FPS, and socket backpressure suppresses additional preview captures. Connection diagnostics sample five bounded requests instead of relying on one successful response. This has not been measured on the school's second-floor Wi-Fi and cannot establish or repair network coverage/routing.

## Earlier baseline from 8 October 2026

Measured locally on 8 October 2026 with 1,000 synthetic identities, 5,000 normalized face embeddings and eight queries per frame. The previous code took 46.17 ms (median of six runs). Batched cached matching takes 1.55 ms (median of 20 warm runs); first-load time is 10.26 ms. This measures database loading and candidate scoring, excluding camera capture, detection and embedding inference. It is not an overall FPS or accuracy claim.

- Recognition scores still average enrolled sample similarities. Recognition now requires similarity 0.65 and a 0.12 runner-up margin. Automatic attendance requires three fresh, clear, spatially continuous observations over at least 0.6 seconds, with at least 0.25 seconds between contributing frames. A single fast result cannot mark attendance. Requests remain sequential and use the existing scan cadence; the server rejects repeated images, stale inferences and insufficient quality. Accuracy takes priority over the earlier one-frame speed setting.
- A database revision invalidates the identity cache on enrollment, edits and removal, including changes from another connection.
- Each group attendance observation uses one database connection and one transaction.
- Group recognition supplies live facial landmarks, eliminating the separate preview detection requests while scanning.
- Attendance polling uses one overview request and skips identical table renders. Parent polling skips identical content, waits at most 15 seconds and avoids overlapping scheduled refreshes.
- Search and status filters make the roster easier to review. Camera connection can be cancelled; paused scans abort pending client requests; expired staff sessions return to sign-in.

Validation recorded for the 8 October update: 103 Python tests and three JavaScript camera lifecycle tests passed. An isolated browser test using prerecorded public sample faces confirmed two simultaneous check-ins, ten landmarks and a filtered present roster. User attendance and face records were not used for this test. A private SQLite backup was made before the database migration.

Recognition accuracy and liveness have not been independently validated. Photos can still match; this remains a local prototype.
