"""One in-memory camera source, latest-frame delivery and authenticated staff controls."""
import secrets
import threading
import time
import uuid
from contextlib import nullcontext
from PIL import Image
from biometrics import FaceError, jpeg_dimensions


class SharedCamera:
    def __init__(self, attendance, clock=time.monotonic):
        self.attendance=attendance;self.clock=clock;self.lock=threading.RLock()
        self.frame_changed=threading.Condition(self.lock)
        self.subscribers=set();self.clients=set();self.source=None;self.source_key=None;self.ready=False
        self.running=False;self.session_id=None;self.scanner_id=None;self.epoch=0
        self.action='check_in';self.axis='x';self.direction='positive'
        self.armed=False;self.lease=None;self.retired_lease=None;self.resumed=False
        self.revision=0;self.attendance_revision=0;self.frame=None;self.frame_sequence=0;self.frame_time=0

    def connect(self, preview=True):
        with self.lock:
            if len(self.clients)>=32:raise FaceError('shared_full','Too many staff tabs are connected.')
            client=str(uuid.uuid4());self.clients.add(client)
            if preview:self.subscribers.add(client)
            self.revision+=1;return client

    def disconnect(self, client):
        with self.lock:
            self.clients.discard(client);self.subscribers.discard(client)
            if self.source==client:
                self.lease={'key':self.source_key,'armed':self.armed,'session_id':self.session_id,'expires':self.clock()+30}
                self._release()
            self.revision+=1

    def _release(self):
        self.source=None;self.source_key=None;self.ready=False;self.running=False;self.armed=False;self.session_id=None
        self.frame=None;self.frame_sequence+=1;self.epoch+=1

    def _expire(self):
        if self.lease and self.clock()>self.lease['expires']:
            self.retired_lease=self.lease;self.lease=None;self.revision+=1
        if self.ready and self.clock()-self.frame_time>5:
            self.ready=False;self.running=False;self.frame=None;self.frame_sequence+=1;self.epoch+=1;self.revision+=1

    def snapshot(self, client):
        with self.lock:
            self._expire()
            data={'type':'state','revision':self.revision,'attendance_revision':self.attendance_revision,
                  'client_id':client,'source_id':self.source,'ready':self.ready,'running':self.running,
                  'session_id':self.session_id,'scanner_id':self.scanner_id,'epoch':self.epoch,
                  'action':self.action,'axis':self.axis,'direction':self.direction,'staff_tabs':len(self.clients)}
            data.update(armed=self.armed or bool(self.lease and self.lease['armed']),recovering=bool(self.lease),resumed=self.resumed,viewers=len(self.subscribers)-int(self.source in self.subscribers),preview_enabled=client in self.subscribers)
            if client==self.source:data['source_key']=self.source_key
            return data

    def command(self, client, message):
        kind=message.get('type')
        # Use the same lock order as scan writes so a session cannot finish
        # between selecting it and arming its scanner.
        session_lock = self.attendance.store.lock if kind in ('start', 'claim') else nullcontext()
        with session_lock, self.lock:
            self._expire()
            if client not in self.clients:raise FaceError('shared_missing','Reconnect to the shared camera.')
            if kind=='claim':
                if self.source and self.source!=client:raise FaceError('source_busy','Another staff tab is already sharing its camera.')
                if self.source!=client:
                    lease=self.lease
                    if lease and (not isinstance(message.get('resume_key'),str) or not secrets.compare_digest(message['resume_key'],lease['key'])):
                        raise FaceError('source_reconnecting','The camera is reconnecting. Please wait a moment.')
                    if not lease and self.retired_lease and isinstance(message.get('resume_key'),str) and secrets.compare_digest(message['resume_key'],self.retired_lease['key']):
                        lease=self.retired_lease
                    options=self.attendance.movement_options(message.get('action',self.action),message.get('axis',self.axis),message.get('direction',self.direction))
                    self._release();self.source=client;self.source_key=secrets.token_urlsafe(32)
                    self.resumed=bool(lease)
                    self.retired_lease=None
                    if lease:
                        self.session_id = lease['session_id']
                        self.armed = (lease['armed'] and self.session_id is not None
                                      and self.session_id == self.attendance.active_session_id())
                        self.lease = None
                    else:self.action,self.axis,self.direction=options
            elif kind=='subscribe_preview':
                if message.get('enabled') is True:self.subscribers.add(client)
                else:self.subscribers.discard(client)
            elif kind=='release':
                if client!=self.source:raise FaceError('source_required','Only the camera source can stop sharing.')
                self.lease=None;self._release()
            elif kind=='start':
                if not self.source or not self.ready:raise FaceError('source_missing','Enable and share a camera from the laptop first.')
                active = self.attendance.active_session_id()
                if active is None:raise FaceError('session_missing','Start an attendance session first.')
                if message.get('session_id') is not None and message['session_id']!=active:
                    raise FaceError('session_closed','The previous attendance session has ended.')
                if self.running:return
                self.running=self.armed=True;self.session_id=active;self.scanner_id=str(uuid.uuid4());self.epoch+=1
            elif kind=='pause':
                self.running=self.armed=False;self.epoch+=1
                if self.lease:self.lease['armed']=False
                if self.retired_lease:self.retired_lease['armed']=False
            elif kind=='configure':
                action,axis,direction=self.attendance.movement_options(message.get('action'),message.get('axis'),message.get('direction'))
                self.action=action;self.axis=axis;self.direction=direction;self.running=self.armed=False;self.epoch+=1
                if self.lease:self.lease['armed']=False
                if self.retired_lease:self.retired_lease['armed']=False
            else:raise FaceError('invalid_shared_command','Choose a valid shared camera action.')
            self.revision+=1

    def publish(self, client, frame):
        with self.lock:
            if client!=self.source:raise FaceError('source_required','Only the camera source can publish frames.')
            if self.clock()-self.frame_time<.035 and self.ready:return
            if not isinstance(frame,bytes) or not 4<=len(frame)<=350000:
                raise FaceError('invalid_frame','Shared frame size is invalid.')
            try:
                width, height = jpeg_dimensions(frame)
            except (OSError, ValueError, Image.DecompressionBombError) as error:
                raise FaceError('invalid_frame','Shared preview is not a valid JPEG.') from error
            if not 1 <= width <= 1280 or not 1 <= height <= 1280:
                raise FaceError('invalid_frame','Send a small JPEG preview.')
            self.frame=frame;self.frame_sequence+=1;self.frame_time=self.clock()
            self.frame_changed.notify_all()
            if not self.ready:
                self.ready=True;self.revision+=1
                if self.armed:
                    self.running=True;self.scanner_id=str(uuid.uuid4());self.epoch+=1

    def wait_for_preview_update(self, sequence, attendance_revision):
        with self.frame_changed:
            if sequence == self.frame_sequence and attendance_revision == self.attendance_revision:
                self.frame_changed.wait(timeout=.1)

    def latest(self):
        with self.lock:
            self._expire();return self.frame_sequence,self.frame

    def guard(self, data):
        """Caller holds the lock through the attendance write to reject late/duplicate producers."""
        self._expire()
        if self.source is None:
            if self.lease or data.get('shared_key') is not None:raise FaceError('shared_scan_stopped','The shared camera disconnected.')
            return
        key=data.get('shared_key')
        if (not self.running or not isinstance(key,str) or not secrets.compare_digest(key,self.source_key)
            or data.get('shared_epoch')!=self.epoch or data.get('attendance_session_id')!=self.session_id
            or data.get('scanner_id')!=self.scanner_id):
            raise FaceError('shared_scan_stopped','Use the active shared camera source for this scan.')
        data.update(attendance_action=self.action,crossing_axis=self.axis,entry_direction=self.direction)

    def camera_movement_saved(self):
        # A camera movement updates the roster without changing the active session.
        with self.frame_changed:
            self.attendance_revision += 1
            self.frame_changed.notify_all()

    def attendance_changed(self):
        with self.attendance.store.lock, self.lock:
            active = self.attendance.active_session_id()
            self.attendance_revision+=1
            self.frame_changed.notify_all()
            if self.armed and self.session_id!=active:
                self.running=self.armed=False;self.epoch+=1;self.revision+=1
            if self.lease and self.lease['session_id']!=active:self.lease['armed']=False
            if self.retired_lease and self.retired_lease['session_id']!=active:self.retired_lease['armed']=False
