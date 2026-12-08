import base64
import io
import json
import uuid
import threading
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import cv2
import pytest

from biometrics import FaceError, MAX_FACES, EMBEDDING_DIMENSION
from test_app import setup, image, vector, enroll, fresh_image
from test_attendance import start, clock
from test_tracking import engine, face, smooth_image


class Recognizer:
    def alignCrop(self, image, detected):
        return int(detected[0])
    def feature(self, x):
        return vector(0 if x < 150 else 1)


def group_engine():
    second=face().copy();second[:,[0,4,6,8,10,12]]+=180
    result=engine(np.concatenate([face(),second]));result.recognizer=Recognizer()
    return result


def test_all_faces_receive_independent_quality_and_embeddings():
    detector=group_engine();result=detector.extract_group(smooth_image())
    assert result['face_count']==2 and result['ready_count']==2
    assert result['faces'][0]['box']!=result['faces'][1]['box']
    assert len(result['faces'][0]['landmarks'])==5
    assert np.dot(result['faces'][0]['embedding'],result['faces'][1]['embedding'])==0
    assert 'embedding' not in str(detector.analyze_group(smooth_image()))
    with pytest.raises(FaceError) as error:detector.extract(smooth_image())
    assert error.value.code=='multiple_faces'


def test_one_bad_face_does_not_block_a_good_face():
    detector=group_engine();detector.detector.faces[1,2:4]=40
    result=detector.extract_group(smooth_image())
    assert result['status']=='ready' and result['ready_count']==1
    assert result['faces'][0]['status']=='ready' and result['faces'][1]['code']=='too_small'
    assert 'embedding' not in result['faces'][1]


def test_parallel_embeddings_keep_faces_in_detection_order():
    detector=group_engine();second_finished=threading.Event()
    class OutOfOrderRecognizer(Recognizer):
        def feature(self,x):
            if x < 150:
                assert second_finished.wait(2), 'Other face should run concurrently'
            else:
                second_finished.set()
            return super().feature(x)
    detector.recognizer=OutOfOrderRecognizer()
    with ThreadPoolExecutor(max_workers=2) as pool:
        detector._embedding_pool=pool
        result=detector.extract_group(smooth_image())
    assert result['ready_count']==2
    assert np.array_equal(result['faces'][0]['embedding'],vector(0))
    assert np.array_equal(result['faces'][1]['embedding'],vector(1))
    assert result['faces'][0]['box'][0] < result['faces'][1]['box'][0]


def test_parallel_inference_propagates_errors_without_returning_partial_matches():
    detector=group_engine();second_started=threading.Event()
    class FailingRecognizer(Recognizer):
        def feature(self,x):
            if x < 150:
                assert second_started.wait(2)
                raise FaceError('invalid_embedding','Cannot read this face')
            second_started.set()
            return super().feature(x)
    detector.recognizer=FailingRecognizer()
    with ThreadPoolExecutor(max_workers=2) as pool:
        detector._embedding_pool=pool
        with pytest.raises(FaceError,match='Cannot read this face'):
            detector.extract_group(smooth_image())
        assert not detector._wide_detector.lock.locked()
        detector.recognizer=Recognizer()
        assert detector.extract_group(smooth_image())['ready_count']==2


def test_preview_can_detect_while_group_embeddings_are_running():
    detector = group_engine()
    picture = smooth_image()
    embedding_started = threading.Event()
    resume = threading.Event()

    class SlowRecognizer(Recognizer):
        def feature(self, x):
            embedding_started.set()
            assert resume.wait(5), 'Timed out waiting for preview'
            return super().feature(x)

    detector.recognizer = SlowRecognizer()
    with ThreadPoolExecutor(max_workers=2) as embeddings, ThreadPoolExecutor(max_workers=2) as requests:
        detector._embedding_pool = embeddings
        recognition = requests.submit(detector.extract_group, picture)
        try:
            assert embedding_started.wait(2)
            preview = requests.submit(detector.analyze_group, picture)
            assert preview.result(timeout=2)['face_count'] == 2
            assert not recognition.done()
        finally:
            resume.set()
        assert recognition.result(timeout=2)['ready_count'] == 2


@pytest.mark.parametrize('reason',['small','detection'])
def test_attendance_rejects_unusable_faces_before_recognition_work(reason):
    detector=group_engine();calls=[]
    class CountingRecognizer(Recognizer):
        def feature(self,x):
            calls.append(x)
            return super().feature(x)
    detector.recognizer=CountingRecognizer()
    if reason=='small':detector.detector.faces[1,2:4]=80
    else:detector.detector.faces[1,14]=.8
    picture=np.random.default_rng(42).integers(0,256,(512,512,3),dtype=np.uint8)
    assert detector.extract_group(picture)['ready_count']==2
    calls.clear()
    result=detector.extract_attendance_group(picture)
    assert result['ready_count']==1 and len(calls)==1
    assert result['faces'][1]['code']==('too_small' if reason=='small' else 'uncertain_detection')
    assert 'embedding' not in result['faces'][1]


def test_empty_and_over_capacity_groups_do_not_extract():
    assert engine(None).extract_group(smooth_image())['faces']==[]
    result=engine(np.repeat(face(),MAX_FACES+1,axis=0)).extract_group(smooth_image())
    assert result['code']=='too_many_faces' and result['faces']==[]


def response_faces(vectors):
    return {'status':'ready' if vectors else 'adjust','face_count':len(vectors),'ready_count':len(vectors),
            'message':'Test group','faces':[{'status':'ready','embedding':v,'box':[(int(np.argmax(v))%3)*.3,.1,.2,.4],
            'landmarks':[[.1,.1]]*5,'quality':{'face_size_px':100,'sharpness':20,'detection_score':.99}} for v in vectors]}


def scan_group(client,headers,image,sid,scanner):
    return client.post('/api/recognize/group',json={'image':fresh_image(image),'attendance_session_id':sid,'scanner_id':scanner},headers=headers)


@pytest.mark.parametrize('direct_jpeg', [False, True])
def test_full_resolution_binary_scans_still_require_three_fresh_frames(setup, image, direct_jpeg):
    client,headers,detector,_=setup
    enroll(client,headers,image)
    sid=start(client,headers).json['session']['id'];moment=clock(client)
    scanner=str(uuid.uuid4());received_sizes=[]
    def detect(frame):
        received_sizes.append(frame.shape[:2])
        return response_faces([vector()])
    detector.extract_attendance_group=detect
    for index in range(3):
        picture=np.zeros((720,1280,3),dtype=np.uint8)
        cv2.putText(picture,str(index),(30,60),cv2.FONT_HERSHEY_SIMPLEX,1,(255,255,255),2)
        ok,jpeg=cv2.imencode('.jpg',picture,[cv2.IMWRITE_JPEG_QUALITY,78])
        assert ok
        payload={'attendance_session_id':sid,'scanner_id':scanner,'capture_age_ms':0}
        if direct_jpeg:
            result=client.post('/api/recognize/group', data=jpeg.tobytes(),
                               headers={**headers, 'X-Identiq-Frame':json.dumps(payload)},
                               content_type='image/jpeg')
        else:
            result=client.post('/api/recognize/group',headers=headers,data={
                'payload':json.dumps(payload),'image':(io.BytesIO(jpeg.tobytes()),'frame.jpg')
            })
        assert result.status_code==200
        tracking=result.json['faces'][0]['attendance']
        assert tracking['confirmations']==index+1
        assert tracking['newly_present']==(index==2)
        moment[0]+=.35
    assert received_sizes==[(720,1280)]*3


def prepare(setup,image):
    client,headers,detector,_=setup
    enroll(client,headers,image,name='Alex');detector.vector=vector(1);enroll(client,headers,image,name='Taylor')
    sid=start(client,headers).json['session']['id'];moment=clock(client);scanner=str(uuid.uuid4())
    return client,headers,detector,sid,moment,scanner


def test_group_confirms_each_identity_independently_when_detector_order_changes(setup,image):
    client,headers,detector,sid,moment,scanner=prepare(setup,image)
    for count in (1,2,3):
        order=[vector(),vector(1)] if count%2 else [vector(1),vector()]
        detector.extract_group=lambda frame:response_faces(order)
        result=scan_group(client,headers,image,sid,scanner).json
        assert all(face['attendance']['confirmations']==count for face in result['faces'])
        assert all('embedding' not in face for face in result['faces'])
        assert all(face['attendance']['newly_present']==(count==3) for face in result['faces'])
        moment[0]+=.7
    detail=client.get(f'/api/attendance/sessions/{sid}').json['session']
    assert detail['counts']['present']==2 and all(p['first_seen_at'] for p in detail['roster'])
    repeated=scan_group(client,headers,image,sid,scanner).json
    assert all(not face['attendance']['newly_present'] for face in repeated['faces'])


def test_missing_face_restarts_only_that_identity_confirmation(setup,image):
    client,headers,detector,sid,moment,scanner=prepare(setup,image)
    detector.extract_group=lambda frame:response_faces([vector(),vector(1)])
    scan_group(client,headers,image,sid,scanner);moment[0]+=.7
    detector.extract_group=lambda frame:response_faces([vector()])
    scan_group(client,headers,image,sid,scanner);moment[0]+=.7
    detector.extract_group=lambda frame:response_faces([vector(),vector(1)])
    result=scan_group(client,headers,image,sid,scanner).json['faces']
    assert result[0]['attendance']['status']=='present'
    assert result[1]['attendance']['confirmations']==1


def test_duplicate_identity_faces_mark_neither_and_reset_previous_streak(setup,image):
    client,headers,detector,sid,moment,scanner=prepare(setup,image)
    detector.extract_group=lambda frame:response_faces([vector()])
    detector.extract_group=lambda frame:response_faces([vector(),vector(),vector(1)])
    for _ in range(3):
        result=scan_group(client,headers,image,sid,scanner).json['faces'];moment[0]+=.7
        assert all(face['status']=='ambiguous' and face['attendance']['status']=='unrecognized' for face in result[:2])
    detail=client.get(f'/api/attendance/sessions/{sid}').json['session']
    assert detail['counts']['present']==1
    detector.extract_group=lambda frame:response_faces([vector()])
    assert scan_group(client,headers,image,sid,scanner).json['faces'][0]['attendance']['confirmations']==1


def test_unknown_face_does_not_block_matching_person(setup,image):
    client,headers,detector,sid,moment,scanner=prepare(setup,image)
    detector.extract_group=lambda frame:response_faces([vector(),vector(3)])
    for _ in range(3):result=scan_group(client,headers,image,sid,scanner).json;moment[0]+=.7
    assert result['faces'][0]['attendance']['status']=='present'
    assert result['faces'][1]['status']=='unknown' and result['faces'][1]['attendance']['status']=='unrecognized'


def test_group_quality_analysis_and_selected_person_guard(setup,image):
    client,headers,detector,_,_,_=prepare(setup,image)
    detector.analyze_group=lambda frame:{'status':'ready','face_count':2,'faces':[]}
    assert client.post('/api/analyze',json={'image':image,'group':True},headers=headers).json['face_count']==2
    assert client.post('/api/analyze',json={'image':image,'group':'yes'},headers=headers).status_code==422
    assert client.post('/api/recognize/group',json={'image':image,'person_id':1},headers=headers).status_code==422
    assert client.application.test_client().post('/api/recognize/group',json={},headers=headers).status_code==401


def test_group_empty_invalid_and_separate_scanners_do_not_accumulate(setup,image):
    client,headers,detector,sid,moment,scanner=prepare(setup,image)
    detector.extract_group=lambda frame:response_faces([vector()])
    scan_group(client,headers,image,sid,scanner);moment[0]+=.7
    other=str(uuid.uuid4());scan_group(client,headers,image,sid,other);moment[0]+=.7
    assert scan_group(client,headers,image,sid,scanner).json['faces'][0]['attendance']['confirmations']==2
    moment[0]+=.7
    invalid=client.post('/api/recognize/group',json={'image':'invalid','attendance_session_id':sid,'scanner_id':scanner},headers=headers)
    assert invalid.status_code==422
    assert scan_group(client,headers,image,sid,scanner).json['faces'][0]['attendance']['confirmations']==1
    detector.extract_group=lambda frame:response_faces([])
    assert scan_group(client,headers,image,sid,scanner).json['faces']==[]
    moment[0]+=.7;detector.extract_group=lambda frame:response_faces([vector()])
    assert scan_group(client,headers,image,sid,scanner).json['faces'][0]['attendance']['confirmations']==1


def test_group_cannot_overwrite_manual_correction_or_reopen_session(setup,image):
    client,headers,detector,sid,moment,scanner=prepare(setup,image)
    roster=client.get(f'/api/attendance/sessions/{sid}').json['session']['roster']
    client.patch(f"/api/attendance/sessions/{sid}/records/{roster[0]['id']}",json={'status':'absent'},headers=headers)
    detector.extract_group=lambda frame:response_faces([vector(),vector(1)])
    for _ in range(3):result=scan_group(client,headers,image,sid,scanner).json;moment[0]+=.7
    assert result['faces'][0]['attendance']['status']=='manual_override'
    saved=client.post(f'/api/attendance/sessions/{sid}/finish',json={},headers=headers).json['session']
    assert saved['counts']['present']==1 and saved['counts']['absent']==1
    assert scan_group(client,headers,image,sid,scanner).json['code']=='session_closed'


def test_twenty_faces_are_accepted_and_the_twenty_first_is_over_capacity():
    detector=engine(np.repeat(face(),20,axis=0));detector.recognizer=Recognizer()
    result=detector.extract_group(smooth_image())
    assert MAX_FACES==20 and result['face_count']==20 and len(result['faces'])==20
    assert all(person['status']=='ready' and person['embedding'].shape==(EMBEDDING_DIMENSION,) for person in result['faces'])
    detector.detector.faces=np.repeat(face(),21,axis=0)
    assert detector.extract_group(smooth_image())['code']=='too_many_faces'


def test_twenty_identities_require_fresh_confirmations_before_checking_in(setup,image):
    client,headers,detector,_=setup
    for index in range(20):
        detector.vector=vector(index)
        assert enroll(client,headers,image,name=f'Test student {index+1}').status_code==201
    sid=start(client,headers).json['session']['id']
    group=response_faces([vector(index) for index in range(20)])
    for index,person in enumerate(group['faces']):person['box']=[.01+(index%5)*.19,.01+(index//5)*.24,.15,.22]
    detector.extract_group=lambda frame:group
    scanner=str(uuid.uuid4());moment=clock(client)
    for iteration in range(4):
        response=scan_group(client,headers,image,sid,scanner)
        assert response.status_code==200
        faces=response.json['faces']
        assert len(faces)==20 and len({face['person']['id'] for face in faces})==20
        assert all(face['status']=='matched' and face['attendance']['status']==('present' if iteration>=2 else 'confirming') for face in faces)
        moment[0]+=.7
    attendance=client.application.extensions['attendance'].detail(sid)
    assert attendance['counts']['present']==20 and len(attendance['movements'])==20
    html=client.get('/').text
    assert 'data-max-faces="20"' in html and 'Up to 20 faces together' in html


def test_three_buffered_frames_run_concurrently_and_confirm_in_capture_order(setup, image, monkeypatch):
    client, headers, detector, _ = setup
    enroll(client, headers, image)
    session_id = start(client, headers).json['session']['id']
    moment = clock(client)
    moment[0] = 101
    ages = [650, 320, 20]
    barrier = threading.Barrier(3)
    newer_ready = threading.Event()
    attendance = client.application.extensions['attendance']
    candidates_batch = attendance.store.candidates_batch
    scored = []

    def score(embeddings, **options):
        scored.append(len(embeddings))
        return candidates_batch(embeddings, **options)

    monkeypatch.setattr(attendance.store, 'candidates_batch', score)

    def extract(frame):
        marker = int(frame[0, 0, 0])
        barrier.wait(timeout=3)
        if marker == 30:
            assert newer_ready.wait(3)
        if marker == 150:
            newer_ready.set()
        return response_faces([detector.vector]) | {'message': str(marker)}

    detector.extract_group = extract
    multipart = {'payload': json.dumps({
        'attendance_session_id': session_id, 'scanner_id': str(uuid.uuid4()), 'capture_ages_ms': ages,
    }), 'image': []}
    for marker in (30, 90, 150):
        ok, encoded = cv2.imencode('.jpg', np.full((100, 100, 3), marker, dtype=np.uint8))
        assert ok
        multipart['image'].append((io.BytesIO(encoded.tobytes()), 'frame.jpg'))
    response = client.post('/api/recognize/group', headers=headers, data=multipart)
    assert response.status_code == 200
    scans = response.json['scans']
    assert [scan['message'] for scan in scans] == ['30', '90', '150']
    updates = [scan['faces'][0]['attendance'] for scan in scans]
    assert [update['confirmations'] for update in updates] == [1, 2, 3]
    assert [update['newly_present'] for update in updates] == [False, False, True]
    assert scored == [3]
    assert len(attendance.detail(session_id)['movements']) == 1


@pytest.mark.parametrize('accept', ['*/*', 'application/x-ndjson'])
def test_rapid_check_in_saves_before_later_frames_finish(setup, image, monkeypatch, accept):
    client, headers, detector, _ = setup
    enroll(client, headers, image)
    session_id = start(client, headers).json['session']['id']
    attendance = client.application.extensions['attendance']
    attendance.rapid_capture = True
    first_saved, release_later = threading.Event(), threading.Event()
    original = attendance.observe_group

    def track(*args, **kwargs):
        updates = original(*args, **kwargs)
        if any(update.get('newly_moved') for update in updates):
            first_saved.set()
        return updates

    def extract(frame):
        marker = int(frame[0, 0, 0])
        if marker != 30:
            assert release_later.wait(5)
        result = response_faces([detector.vector])
        result['faces'][0]['quality']['sharpness'] = 40
        return result

    monkeypatch.setattr(attendance, 'observe_group', track)
    detector.extract_group = extract
    body = {'payload': json.dumps({'attendance_session_id': session_id, 'scanner_id': str(uuid.uuid4()),
                                  'capture_ages_ms': [80, 40, 0]}), 'image': []}
    for marker in (30, 90, 150):
        ok, encoded = cv2.imencode('.jpg', np.full((100, 100, 3), marker, np.uint8))
        assert ok
        body['image'].append((io.BytesIO(encoded.tobytes()), 'frame.jpg'))
    delivered, first_scans = threading.Event(), []

    def post():
        with client.post('/api/recognize/group', data=body, headers={**headers, 'Accept': accept}) as response:
            if accept != 'application/x-ndjson':
                return response.json['scans']
            assert response.mimetype == accept
            iterator = iter(response.response)
            first_scans.append(json.loads(next(iterator))['scan'])
            delivered.set()
            rest = [json.loads(line) for line in iterator]
            assert rest[-1] == {'done': True}
            return [*first_scans, *[record['scan'] for record in rest[:-1]]]

    with ThreadPoolExecutor(max_workers=1) as pool:
        response = pool.submit(post)
        try:
            assert first_saved.wait(3), 'Held frames delayed an otherwise eligible check-in'
            assert len(attendance.detail(session_id)['movements']) == 1
            if accept == 'application/x-ndjson':
                assert delivered.wait(3), 'Saved check-in was not delivered while later frames waited'
                assert first_scans[0]['faces'][0]['attendance']['newly_moved']
            assert not response.done()
        finally:
            release_later.set()
        outcomes = response.result(timeout=3)
    assert [scan['faces'][0]['attendance']['newly_moved'] for scan in outcomes] == [True, False, False]


@pytest.mark.parametrize('packed', [False, True])
def test_rapid_burst_validates_every_image_before_saving(setup, image, monkeypatch, packed):
    import app

    client, headers, detector, _ = setup
    enroll(client, headers, image)
    session_id = start(client, headers).json['session']['id']
    attendance = client.application.extensions['attendance']
    attendance.rapid_capture = True
    inference_before_error = threading.Event()
    decode_frame = app.decode_frame

    def decode(value):
        if value in ('malformed JPEG', b'malformed JPEG'):
            assert inference_before_error.wait(3), 'An earlier frame waited for the malformed JPEG'
        return decode_frame(value)

    def extract(frame):
        if not packed or frame[0, 0, 0] == 255:
            inference_before_error.set()
        result = response_faces([detector.vector])
        result['faces'][0]['quality']['sharpness'] = 40
        return result

    monkeypatch.setattr(app, 'decode_frame', decode)
    detector.extract_group = extract
    metadata = {
        'attendance_session_id': session_id, 'scanner_id': str(uuid.uuid4()),
        'capture_ages_ms': [40, 0],
    }
    if packed:
        first = base64.b64decode(image.split(',', 1)[1])
        encoded, jpeg = cv2.imencode('.jpg', np.full((100, 100, 3), 255, dtype=np.uint8))
        assert encoded
        second = jpeg.tobytes()
        invalid = b'malformed JPEG'
        metadata['image_sizes'] = [len(first), len(second), len(invalid)]
        metadata['capture_ages_ms'] = [80, 40, 0]
        response = client.post('/api/recognize/group', data=first + second + invalid, content_type=app.JPEG_BURST,
                               headers={**headers, 'X-Identiq-Frame':json.dumps(metadata), 'Accept':'application/x-ndjson'})
    else:
        response = client.post('/api/recognize/group', headers=headers,
                               json={**metadata, 'images':[image, 'malformed JPEG']})
    assert response.status_code == 422 and response.json['code'] == 'invalid_image'
    assert not attendance.detail(session_id)['movements']


def test_packed_burst_reuses_exact_jpeg_without_counting_it_twice(setup, image):
    from app import JPEG_BURST

    client, headers, detector, _ = setup
    enroll(client, headers, image)
    session_id = start(client, headers).json['session']['id']
    attendance = client.application.extensions['attendance']
    attendance.rapid_capture = True
    inferred = []

    def extract(frame):
        inferred.append(int(frame[0, 0, 0]))
        return response_faces([detector.vector])

    detector.extract_attendance_group = extract
    first, last = (cv2.imencode('.jpg', np.full((100, 100, 3), value, np.uint8))[1].tobytes()
                   for value in (30, 90))
    metadata = {'attendance_session_id': session_id, 'scanner_id': str(uuid.uuid4()),
                'capture_ages_ms': [650, 320, 0], 'image_sizes': [len(first), len(first), len(last)]}
    response = client.post('/api/recognize/group', data=first + first + last, content_type=JPEG_BURST,
                           headers={**headers, 'X-Identiq-Frame': json.dumps(metadata)})

    assert response.status_code == 200
    assert sorted(inferred) == [30, 90]
    updates = [scan['faces'][0]['attendance'] for scan in response.json['scans']]
    assert [update['confirmations'] for update in updates] == [1, 1, 2]
    assert not attendance.detail(session_id)['movements']


def test_empty_jpeg_cache_keeps_attendance_ordering(setup, image):
    client, headers, detector, _ = setup
    enroll(client, headers, image)
    session_id = start(client, headers).json['session']['id']
    moment = clock(client)
    capture = {'attendance_session_id': session_id, 'scanner_id': str(uuid.uuid4()), 'capture_age_ms': 0}
    inferred = []

    def extract(frame):
        marker = int(frame[0, 0, 0])
        inferred.append(marker)
        return (response_faces([]) | {'code': 'no_face'}) if marker == 30 else response_faces([detector.vector])

    detector.extract_attendance_group = extract
    empty, face, updated_face = (cv2.imencode('.jpg', np.full((100, 100, 3), marker, np.uint8))[1].tobytes()
                                 for marker in (30, 90, 100))

    def scan(jpeg):
        moment[0] += .25
        return client.post('/api/recognize/group', data=jpeg, content_type='image/jpeg',
                           headers={**headers, 'X-Identiq-Frame': json.dumps(capture)}).json

    assert scan(empty)['code'] == 'no_face'
    assert scan(face)['faces'][0]['attendance']['confirmations'] == 1
    assert scan(updated_face)['faces'][0]['attendance']['confirmations'] == 2
    assert scan(empty)['code'] == 'no_face'
    assert scan(face)['faces'][0]['attendance']['confirmations'] == 1
    assert inferred == [30, 90, 100, 90]
    assert not client.application.extensions['attendance'].detail(session_id)['movements']


@pytest.mark.parametrize('ages', [[0, 320, 650], [650, 650, 0], [1600, 320, 0], [650, 0]])
def test_group_batch_rejects_bad_capture_order_or_age(setup, image, ages):
    client, headers, detector, _ = setup
    enroll(client, headers, image)
    session_id = start(client, headers).json['session']['id']
    detector.extract_group = lambda frame: pytest.fail('Invalid batches should not run inference')
    response = client.post('/api/recognize/group', headers=headers, json={
        'attendance_session_id': session_id, 'scanner_id': str(uuid.uuid4()),
        'images': [image] * 3, 'capture_ages_ms': ages,
    })
    assert response.json['code'] == 'invalid_request'
