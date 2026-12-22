"""Standalone Windows MixAmp/A50 bridge. Built on MixAmp-Fixed.py (same live control).
py MixAmp-Calibrated.py --measure    # guided dial measurement. Never touches the A50.
py MixAmp-Calibrated.py              # live control (measured profile if saved, else auto-profile)
py MixAmp-Calibrated.py --quick      # short re-measure after a level change (small dial). Never touches the A50.
py MixAmp-Calibrated.py --rollback   # stop using the measured profile (file kept)
py MixAmp-Calibrated.py --calibrate  # old sweep learning (backs up auto-profile first)
py MixAmp-Calibrated.py --install    # copy to LocalAppData, launch, run at user logon
py MixAmp-Calibrated.py --remove     # stop background instance and remove logon entry
py MixAmp-Calibrated.py --devices    # once: pick the headset and speaker outputs for the small dial
Small Game/Voice dial: Game side = headset (big dial sets the A50), Voice side = speakers
(big dial sets the speakers). Speaker mode is the only thing that writes to Windows: it
switches the default output and sets the speakers' own volume. Nothing else is written:
no master volume of other devices, no input gain, no routing of apps, no USB knob settings.
"""
import sys, os, re, json, math, time, ctypes, subprocess, shutil, argparse, collections
from pathlib import Path
from contextlib import contextmanager
from threading import Lock
from time import sleep, monotonic

ROOT = Path(os.environ.get("LOCALAPPDATA",str(Path.home()))) / "KnobController" / "MixAmpA50"
CAL = ROOT / "auto-profile.json"
ANGLE = ROOT / "angle-profile.json"
APP = ROOT / "MixAmp-Calibrated.py"
HALT = ROOT / "stop"
RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
NAME = "MixAmpA50Bridge"
# Tone pitches. Since 21 Dec 2026 (evening) the tones sit at 19-21.4 kHz, above hearing: the
# Realtek chip bleeds a little of its MIC input into the speaker output, and up here that bleed
# is inaudible. The MixAmp passes these pitches (Dec 21 test: both channels within 3 dB of
# 2 kHz up to 21.5 kHz) and the background is far quieter than at 1-4 kHz.
# Every Game, Voice and noise-band pitch is a multiple of 50 Hz apart from the others, so the
# 20 ms analysis windows see no leakage between them. MIXAMP_LOWTONES=1 restores the old set
# (used only by the regression tests recorded with it).
LOWTONES = os.environ.get('MIXAMP_LOWTONES') == '1'
if LOWTONES:
    FREQ = (740,1260,1780,2740,3860)
    BANDS = (1520,1640,1940,2140,2460,2580,2920,3080,3420,3620,4040,4180,1000)
else:
    FREQ = (19000,19600,20200,20800,21400)
    BANDS = (17600,17800,18000,18200,18400,18600,21700,21900,22100,22300,22500,22700,1000)
BLOCK = .05
STD_DB = -34.          # existing pilot: all five tones at -34 dBFS each
BOOST_PEAK = .40       # stronger pilot: digital peak cap (about -8 dBFS)
# Second tone set on the MixAmp Voice channel (small Game/Voice dial). Far above the Game
# tones and noise bands so neither set leaks into the other's readings.
VFREQ = (2040,2240,2680,3260) if LOWTONES else (19300,19900,20500,21100)
VOICE_PEAK = .60       # Voice tones during measurement; live level is set from the measured peak
# Level of the set not in use: louder only when the big dial is low enough. With the high
# tones the background is so low that -12 dB reads the small dial all the way down, so the
# full-level tier (which could overload Line In on a fast turn up at the centre) is not used.
TIERS = (-24.,-12.,0.) if LOWTONES else (-24.,-12.)
TIER_UP = 3. if LOWTONES else 4.    # dB of spare headroom before the quiet set gets louder
TIER_DOWN = 1. if LOWTONES else 2.  # ...and the spare headroom at which it gets quieter again
MAX_GAIN = .95         # digital peak cap for any tone set
REF_DB = -6.           # end-of-small-dial references are taken this much quieter (no overload risk)
HEADROOM = .85         # Line In peak budget at 3 o'clock with both sets playing
SIDE_DB = 6.           # small dial must be this far into a half...
SIDE_S = .25           # ...for this long before the mode changes
HALF_DB = 1.0          # a reading from the active set counts only while its channel is at full
SWITCH_S = .35         # readings ignored for this long after a mode change (output latency)
MODES = ROOT / "modes.json"
PS5 = ROOT / "ps5.on"  # present = PS5 mode: tones off, Line In played straight to the speakers
ZERO_SYNC = not LOWTONES  # the big dial at 0 always takes over (regression tests keep the old rule)
NEAR = .80             # already in step: at rest, the dial would set this volume or the very next one
NEAR_WHEEL = .60       # the same after the A50's own wheel moved it, so one click of the wheel is never undone
CARRY_S = 1.           # after a stutter this short, a dial that was in control stays in control
OFF_0 = .95            # clearly turned up from 0
LEAST, SLOW, FAST = .4, .6, 1.5   # out of step: away from the dial's mark at 0.4-0.6 of the hand, towards it at 1.5
UPMAX, DOWNMAX = 2., 3. # ...and never louder faster than twice the hand
PLAY = .35             # a turn this small (2 degrees) could be noise, so it does nothing yet
ZERO_P = .3            # "at 0": the reading is within 0.3 of a volume step of zero
PS5_BOOST_DB = 12.     # PS5 mode: the sound reaching Line In is weak
STATUS = {}            # read by the app window: mode, level, message
CURRENT = {}           # the live Audio object, for the app's dial picture
VOICE_GONE = [None]    # since when the MixAmp's Voice output has been missing
AFTER_PS5 = [None]     # when PS5 mode last ended, until the tones are heard again
REST = None            # set by the app: says when nobody needs the dial (PC locked, nothing playing)
DEFAULT_IDS = [2,4,0,1] if LOWTONES else [0,1,2,3]
SETTLE = .35           # discard this much after switching the pilot
# Each visit: pilot off, standard pilot, stronger pilot, standard again (stability).
SEQ = (('off',0,.85),('std',1,1.25),('boost',2,1.25),('std2',1,.85))

def prompt(text,theta=None):
    """Console prompt. The simulator replaces this."""
    return input(text)

def pilot_table(rate,pilot,gain_db=0.):
    t=np.arange(rate)/rate
    out=np.zeros(rate)
    fs=pilot.get('freqs') or [FREQ[i] for i in pilot['ids']]
    for f,a,ph in zip(fs,pilot['amp_db'],pilot['phases']):
        out+=10**((a+gain_db)/20)*np.sin(2*np.pi*f*t+ph)
    return out.astype('float32')

def tone_pilot(rate,freqs,peak,name,seed=20261221):
    """Low-peak sum of integer-frequency tones (loops every second). Deterministic."""
    rng=np.random.default_rng(seed)
    t=np.arange(rate)/rate
    waves=[np.sin(2*np.pi*f*t) for f in freqs]
    cosw=[np.cos(2*np.pi*f*t) for f in freqs]
    best=None
    for trial in range(48):
        ph=[0.]+[float(v) for v in rng.uniform(0,2*np.pi,len(freqs)-1)]
        sm=sum(w*np.cos(p)+c*np.sin(p) for w,c,p in zip(waves,cosw,ph))
        pk=float(np.max(np.abs(sm)))
        if best is None or pk<best[0]: best=(pk,ph)
    amp=min(peak/best[0],10**(-12/20))
    return dict(name=name,freqs=list(freqs),ids=list(range(len(freqs))),amp_db=[float(20*np.log10(amp))]*len(freqs),phases=best[1])

def std_pilot():
    return dict(name='standard',ids=list(range(len(FREQ))),amp_db=[STD_DB]*len(FREQ),phases=[0.]*len(FREQ))

def boost_pilot(rate,ids):
    """Same tones as the auto profile, louder, with low-peak phases. Deterministic."""
    rng=np.random.default_rng(20261221)
    t=np.arange(rate)/rate
    waves=[np.sin(2*np.pi*FREQ[i]*t) for i in ids]
    cosw=[np.cos(2*np.pi*FREQ[i]*t) for i in ids]
    best=None
    for trial in range(48):
        ph=[0.]+[float(v) for v in rng.uniform(0,2*np.pi,len(ids)-1)]
        s=sum(w*np.cos(p)+c*np.sin(p) for w,c,p in zip(waves,cosw,ph))
        peak=float(np.max(np.abs(s)))
        if best is None or peak<best[0]: best=(peak,ph)
    amp=min(BOOST_PEAK/best[0],10**(-12/20))
    return dict(name='boost',ids=list(ids),amp_db=[float(20*np.log10(amp))]*len(ids),phases=best[1])
def log(msg):
    if sys.stdout:
        print(msg,flush=True)
    else:
        try:
            path=ROOT/"status.log"
            mode="w" if path.exists() and path.stat().st_size>100000 else "a"
            with path.open(mode,encoding="utf8") as f:
                print(time.strftime("%F %T"),msg,file=f)
        except OSError: pass

def deps(background):
    global np,sd,hid
    if not background:
        from importlib.util import find_spec
        missing=[pkg for mod,pkg in [('numpy','numpy'),('sounddevice','sounddevice'),('hid','hidapi')] if not find_spec(mod)]
        if missing:
            subprocess.run([sys.executable,'-m','pip','install','--only-binary=:all:',*missing],check=True)
    import numpy as np, sounddevice as sd, hid
    if not hasattr(hid,'device'): raise RuntimeError('Need the hidapi Python package.')

# Gen 5 hardware protocol. Verify the headset level before each volume change.

_lock = Lock()

@contextmanager
def _station():
    with _lock:
        matches = [d for d in hid.enumerate(0x046D, 0x0B1C)
                   if d.get("usage_page") == 0xFF32 and d.get("usage") == 0x74]
        if len(matches) != 1:
            raise RuntimeError(f"Expected one A50 Gen 5 in USB PC mode, found {len(matches)}")
        device = hid.device()
        device.open_path(matches[0]["path"])
        try:
            yield device
        finally:
            device.close()

def _send(device, prefix):
    if device.write(bytes(prefix).ljust(64, b"\0")) != 64:
        raise OSError("Incomplete A50 write")

def _read(device):
    _send(device, [2, 12, 3, 0, 8, 12])
    deadline = monotonic() + 0.4
    for _ in range(12):
        ms = int((deadline - monotonic()) * 1000)
        if ms <= 0:
            break
        b = device.read(64, ms)
        if not b:
            break
        if (len(b) >= 9 and b[0] == 2 and b[1] == 12 and b[2] >= 6
                and b[4] == 8 and 0 <= b[8] <= 21):
            return b[8]
    raise TimeoutError("No valid A50 volume reply")

def plain_name(n):
    # Windows numbers a USB audio device by port ("Headphones (2- Astro MixAmp Pro Game)"); moving the
    # MixAmp to another USB port can change the number. Same device, same levels: ignore it.
    return re.sub(r'\(\d+- ', '(', n) if isinstance(n,str) else n

def same_devices(a,b):
    return [plain_name(x) for x in a]==[plain_name(x) for x in b]

def select(sd):
    api=next(i for i,a in enumerate(sd.query_hostapis()) if 'WASAPI' in a['name'])
    outs=[]; ins=[]
    for i,d in enumerate(sd.query_devices()):
        if d['hostapi']!=api: continue
        name=d['name'].casefold()
        if d['max_output_channels']>=2 and 'astro mixamp pro game' in name:
            outs.append((i,d))
        if d['max_input_channels'] and 'line in' in name and 'realtek' in name:
            ins.append((i,d))
    if len(outs)!=1 or len(ins)!=1:
        raise RuntimeError(f'Need exactly one Astro MixAmp Pro Game output and Realtek Line In. Found {len(outs)} and {len(ins)}.')
    return outs[0],ins[0]

def select_voice(sd):
    api=next(i for i,a in enumerate(sd.query_hostapis()) if 'WASAPI' in a['name'])
    found=[(i,d) for i,d in enumerate(sd.query_devices()) if d['hostapi']==api and d['max_output_channels']>=1
           and 'astro mixamp pro voice' in d['name'].casefold()]
    return found[0] if len(found)==1 else None

def analyzer(rate,n):
    w=np.hanning(n)
    t=np.arange(n)/rate
    freqs=np.array(FREQ+BANDS)
    k=2*w*np.exp(-2j*np.pi*freqs[:,None]*t)/w.sum()
    def analyze(x):
        vals=np.abs(np.einsum('ij,jk->ik',k,x,optimize=False))
        return 20*np.log10(np.maximum(vals,1e-9)),float(np.max(np.abs(x)))
    return analyze

class Audio:
    def __init__(self,journal=None):
        self.journal=journal
        self.latest=None
        self.hz=0
        self.rows=collections.deque(maxlen=980)
        self.bad=0
        self.phase=0
        self.streams=[]
        self.outtime=0
        self.capture=None
        self.vout=None; self.vhz=0; self.vphase=0; self.vtables={}; self.vouttime=0; self.dual=False
    def open(self,cal,measure=None,voice=False,dual=False):
        """measure: list of tone ids for the stronger pilot (measurement mode only).
        voice: also open the MixAmp Voice output (measurement). dual: live headset/speaker mode."""
        (oi,o),(ii,i)=select(sd)
        self.names=[o['name'],i['name']]
        self.rate=int(o['default_samplerate'])
        sr=int(i['default_samplerate'])
        ch=min(2,i['max_input_channels'])
        self.sr=sr
        self.profile=[*self.names,self.rate,sr,ch,o['max_output_channels']]
        if cal and not same_devices(self.profile,cal['profile']): raise RuntimeError('Audio devices or format changed. Recalibrate.')
        if measure is not None:
            # Raw blocks are kept in memory only, for analysis. Nothing is saved as audio.
            n=round(sr*.010)
            self.detector=None
            self.capture=collections.deque(maxlen=900)
            self.pilots={1:std_pilot(),2:boost_pilot(self.rate,measure)}
            self.tables={1:sum(10**(-34/20)*np.sin(2*np.pi*f*np.arange(self.rate)/self.rate) for f in FREQ).astype('float32'),
                         2:pilot_table(self.rate,self.pilots[2])}
            log(f'Pilot ONLY to {self.names[0]}. Reading {self.names[1]}. Measurement only.')
            if voice:
                vd=select_voice(sd)
                if vd:
                    self.vdev=vd; self.vrate=int(vd[1]['default_samplerate'])
                    self.vpilot=tone_pilot(self.vrate,VFREQ,VOICE_PEAK,'voice')
                    self.vtables={1:pilot_table(self.vrate,self.vpilot)}
        else:
            if cal and cal.get('kind')=='angle':
                log(f"Pilot ONLY to {self.names[0]} ({cal['pilot']['name']}, {cal['pilot']['amp_db'][0]:.1f} dBFS per tone). Reading {self.names[1]}.")
            else:
                log(f'Pilot ONLY to {self.names[0]} at -34 dBFS per tone. Reading {self.names[1]}.')
            n=round(sr*(.010 if cal else BLOCK))
            vd=select_voice(sd) if dual else None
            if dual and not vd:
                # After a USB dropout the Voice half comes back a little later than the Game half. Wait for it.
                if VOICE_GONE[0] is None: VOICE_GONE[0]=monotonic()
                if ZERO_SYNC and monotonic()-VOICE_GONE[0]<15.: raise RuntimeError('MixAmp still starting (Voice output not there yet)')
                log('MixAmp Voice output not found. Speaker mode off; headset only.')
            elif dual: VOICE_GONE[0]=None
            self.dual=bool(dual and vd)
            if self.dual:
                dd=cal['dual']; self.vdev=vd; self.vrate=int(vd[1]['default_samplerate'])
                if self.vrate!=dd['voice']['rate']: raise RuntimeError('MixAmp Voice format changed. Run --measure again.')
                go,vo=dd['game_offset_db'],dd['voice_offset_db']
                # key 1 = full; key 2+i = quiet tier i (TIERS[i] dB below full)
                self.tables={1:pilot_table(self.rate,cal['pilot'],go)}
                self.vtables={1:pilot_table(self.vrate,dd['voice']['pilot'],vo)}
                for k,g in enumerate(TIERS):
                    self.tables[2+k]=pilot_table(self.rate,cal['pilot'],go+g)
                    self.vtables[2+k]=pilot_table(self.vrate,dd['voice']['pilot'],vo+g)
                self.detector=DualDetector(sr,n,cal)
                self.detector.apply=self.levels
                log(f"Headset/speaker mode on. Voice tones ONLY to {vd[1]['name']}.")
            else:
                self.detector=Detector(sr,n,cal) if cal else None
            if not cal: self.measure=analyzer(sr,n)
            if self.dual: pass
            elif cal and cal.get('kind')=='angle':
                self.tables={1:pilot_table(self.rate,cal['pilot'])}
            else:
                self.tables={1:sum(10**(-34/20)*np.sin(2*np.pi*f*np.arange(self.rate)/self.rate) for f in FREQ).astype('float32')}
        self.n=n
        self.inp=sd.InputStream(device=ii,channels=ch,samplerate=sr,blocksize=n,latency="low",dtype='float32',callback=self.record)
        self.streams.append(self.inp)
        self.out=sd.OutputStream(device=oi,channels=o['max_output_channels'],samplerate=self.rate,
                                 dtype='float32',callback=self.play)
        self.streams.append(self.out)
        if getattr(self,'vdev',None) and (self.dual or measure is not None):
            vi,vdd=self.vdev
            self.vout=sd.OutputStream(device=vi,channels=vdd['max_output_channels'],samplerate=self.vrate,
                                      dtype='float32',callback=self.vplay)
            self.streams.append(self.vout)
        self.inp.start()
        self.out.start()
        if self.vout is not None: self.vout.start()
    def levels(self,mode,tier):
        """Live dual mode: full tones for the mode in use; the other set at its quiet tier."""
        self.hz=1 if mode=='headset' else 2+tier
        self.vhz=1 if mode=='speakers' else 2+tier
    def set_mode(self,mode,now):
        self.detector.set_mode(mode,now)
    def vplay(self,out,n,t,status):
        out.fill(0)
        if status: self.bad+=1
        f=self.vhz
        if f:
            a=self.vtables[f]; r=len(a)
            p=self.vphase
            m=min(n,r-p)
            out[:m,:]=a[p:p+m,None]
            if n>m: out[m:,:]=a[:n-m,None]
            self.vphase=(p+n)%r
        self.vouttime=monotonic()
    def play(self,out,n,t,status):
        out.fill(0)
        if status: self.bad+=1
        f=self.hz
        if f:
            a=self.tables[f]
            p=self.phase
            m=min(n,self.rate-p)
            out[:m,:]=a[p:p+m,None]
            if n>m: out[m:,:]=a[:n-m,None]
            self.phase=(p+n)%self.rate
        self.outtime=monotonic()
    def record(self,x,n,t,status):
        if status: self.bad+=1
        cap=getattr(self,'capture',None)
        if cap is not None:
            cap.append((monotonic(),x.copy(),self.bad))
            return
        if self.detector is not None:
            row=self.detector.step(monotonic(),x,self.bad)
            self.journal.frames.append(row)
            self.journal.recent.append(row)
            self.latest=row
            return
        db,peak=self.measure(x)
        self.rows.append((monotonic(),db,peak,self.bad))
    def alive(self):
        now=monotonic()
        cap=getattr(self,'capture',None)
        if cap is not None: latest=cap[-1] if cap else None
        else: latest=self.latest if self.detector is not None else (self.rows[-1] if self.rows else None)
        ok=self.out.active and self.inp.active and latest is not None and now-latest[0]<.35 and now-self.outtime<.35
        if ok and self.vout is not None and self.dual:
            ok=self.vout.active and now-self.vouttime<.35
        return ok
    def close(self):
        self.hz=0; self.vhz=0
        for s in reversed(self.streams):
            try: s.close()
            except Exception: pass
        self.streams.clear()

def sample(a,hz):
    a.hz=hz
    sleep(.55)
    t=monotonic()
    sleep(1.45)
    rows=[r for r in list(a.rows) if r[0]>=t]
    if len(rows)<20 or not a.alive(): raise RuntimeError('Too few fresh samples. Check Line In and USB.')
    return np.stack([r[1] for r in rows]),max(r[2] for r in rows),rows[-1][3]-rows[0][3]

def scan(a):
    """Measure input with pilot off, then passively collect one out-and-back sweep."""
    log('Learning only. Headset volume is untouched. Start at either stop.')
    log('Measuring background for 2 seconds ...')
    q,peak,_=sample(a,0)
    if not peak<.98: raise RuntimeError('Line In is clipping. Pause other audio.')
    floor=np.percentile(q[:,:len(FREQ)],95,axis=0)
    a.hz=1
    sleep(.7)
    a.rows.clear()
    log('Hold that end for 2 seconds ...')
    sleep(2)
    log('GO. Slowly sweep all the way to the other end, hold for 2 seconds,')
    log('then return slowly to the starting end and hold. About 5 seconds each way.')
    start=monotonic()
    hint=False
    best=-200
    while monotonic()-start<42:
        sleep(.55)
        if HALT.exists(): raise KeyboardInterrupt()
        if not a.alive(): raise RuntimeError('Audio stream stopped during sweep.')
        rows=list(a.rows)
        if len(rows)<6: continue
        now=monotonic()
        db=np.stack([r[1] for r in rows])
        peaks=np.asarray([r[2] for r in rows])
        if np.any(peaks[-10:]>=.98):
            raise RuntimeError('Clipping detected. Check playback and the cable.')
        t=np.asarray([r[0] for r in rows])
        clean=np.isfinite(peaks)&(peaks<.98)
        clean[1:]&=(np.diff(t)<.19)&(np.diff([r[3] for r in rows])==0)
        x=db[:,:len(FREQ)]
        bg=np.maximum(floor[None,:,:],np.median(db[:,len(FREQ):-1],axis=1)[:,None,:])
        margin=np.median(x[-6:]-bg[-6:],axis=0)
        strength=float(np.max(np.sort(margin,axis=0)[-2]))
        best=max(best,strength)
        stamp=int(now-start)
        if strength>16: msg=f'{strength:.0f} dB above noise'
        else: msg='quiet end or no return'
        if not hint and stamp>=17:
            log('Still learning. Repeat in either direction, pausing at each end.')
            hint=True
        if sys.stdout: print(f'\r  {stamp:2d}s  {msg:<30}',end='',flush=True)
        if len(rows)<90: continue
        cal=learn(x,bg,clean)
        if cal:
            a.hz=0
            log('\nLearned from two passes. No A50 commands sent during learning.')
            cal['profile']=a.profile
            temp=CAL.with_suffix('.tmp')
            temp.write_text(json.dumps(cal,indent=2,allow_nan=False))
            if CAL.exists():
                backup=ROOT/('auto-profile.backup-'+time.strftime('%Y%m%d-%H%M%S')+'.json')
                shutil.copy2(CAL,backup)
                log(f'Previous auto profile kept as {backup.name}')
            temp.replace(CAL)
            log(f"PASS  input {cal['channel']+1}, frequencies {[FREQ[i] for i in cal['ids']]}, usable span {cal['span']:.1f} dB.")
            log('The weakest reliable part maps to zero. If the signal disappears, volume freezes.')
            input('Return the big dial to a comfortable position. Press Enter to start live control. ')
            return cal
    a.hz=0
    log(f'\nBest two-tone margin {best:.1f} dB. Input peak {float(np.max(peaks)):.3f}.')
    for c in range(x.shape[-1]):
        high=np.percentile(x[:,:,c],97,axis=0)
        log(f'Channel {c+1} peak levels {np.round(high,1).tolist()} dBFS, off {np.round(floor[:,c],1).tolist()} dBFS')
    if best<18: raise RuntimeError('No clear return. Check the headphone-to-Line In lead, Game/Voice balance at centre and PC mode.')
    raise RuntimeError('No repeatable full sweep. Profile unchanged. Share the summary above.')

def runs(mask,n):
    edges=np.flatnonzero(np.diff(np.r_[False,mask,False].astype(int)))
    return [(int(a),int(b)) for a,b in zip(edges[::2],edges[1::2]) if b-a>=n]

def leg(y,direction):
    # Starting at the high end, require a continuous traversal of the range.
    # A sudden unplug, one transient, or a mute button cannot teach a curve.
    if direction<0: y=y[::-1]
    ok=np.flatnonzero(np.isfinite(y))
    if len(ok)<14: return 0.
    v=y[ok]
    # End at the first extended gap after leaving the high end.
    gaps=np.flatnonzero((np.diff(ok)>5)|(np.abs(np.diff(v))>7))
    if gaps.size: v=v[:gaps[0]+1]
    if len(v)<14 or v[0]>2: return 0.
    extent=float(np.percentile(v,96))
    if extent<16 or np.sum(np.maximum(0,-np.diff(v)-.35))>max(4,.18*extent): return 0.
    if len(np.unique(np.floor(v/2)))<max(7,extent*.34): return 0.
    return extent

def traversal(v,strong,weak):
    # v is attenuation below maximum in dB. Need two legs in opposite directions.
    # A low stop can be silent. Silence never becomes an actual reading.
    highs=runs(strong,9)
    lows=runs(weak,10)
    if not highs or not lows: return 0.
    marks=sorted([(a,b,1) for a,b in highs]+[(a,b,0) for a,b in lows])
    compact=[]
    for a,b,h in marks:
        if compact and compact[-1][2]==h:
            compact[-1]=(compact[-1][0],b,h)
        else: compact.append((a,b,h))
    for i in range(len(compact)-3,-1,-1):
        A,B,C=compact[i:i+3]
        if C[1]<len(v)-6: continue
        legs=[]
        for (a,b,h),(c,d,_) in ((A,B),(B,C)):
            # Include some samples within the two stops, but not a whole dwell.
            seq=v[max(a,b-6):min(c+6,d)]
            legs.append(leg(seq,1 if h else -1))
        if min(legs)>=16 and abs(legs[0]-legs[1])<=max(5.,.22*max(legs)):
            return min(legs)
    return 0.

def learn(x,bg,clean):
    from itertools import combinations
    best=None
    # A weak channel can fade halfway down even when the other is tracking.
    # Do not count that fade as a stop while any channel shows a strong pair.
    pair_margin=np.max(np.sort(x-bg,axis=1)[:,-2,:],axis=1)
    for c in range(x.shape[2]):
        col=x[:,:,c]
        if not np.isfinite(col).all(): continue
        h=np.percentile(col[clean],97,axis=0) if clean.any() else np.full(len(FREQ),-180.)
        floor=np.percentile(bg[:,:,c],90,axis=0)
        candidates=np.flatnonzero(h-floor>=35)
        for j,k in combinations(candidates.tolist(),2):
            att=h[[j,k]]-col[:,[j,k]]
            good=clean & ((col[:,[j,k]]-bg[:,[j,k],c])>=18).all(axis=1)
            good &= np.abs(att[:,0]-att[:,1])<=1.55
            if good.sum()<40: continue
            y=att.mean(axis=1)
            v=np.where(good,y,np.nan)
            strong=good & (np.abs(y)<.8)
            if not runs(strong,9): continue
            # Quiet plateau or vanishing signal after a smooth traversal.
            # Detect a low stop by stability or silence, not a timed prompt.
            weak=clean & (~good | (y>15))
            rolling=np.lib.stride_tricks.sliding_window_view(y,9)
            stable=np.r_[np.zeros(8,dtype=bool),np.ptp(rolling,axis=1)<1.35]
            # Label low endpoint dwells and include nearby fading samples on both sides.
            near=weak & ((stable & good) | ((~good) & (pair_margin<19)))
            if not runs(near,10): continue
            extent=traversal(v,strong,near)
            if not extent: continue
            top=np.median(col[strong],axis=0)
            span=min(extent-.65,min(top[j]-floor[j],top[k]-floor[k])-20,50.)
            if span<15: continue
            ids=[j,k]
            # Add other pilots only if their movement agrees with the chosen pair.
            for m in candidates:
                if m in ids or top[m]-floor[m]<span+20: continue
                keep=good & (y<=span)
                if np.percentile(np.abs((top[m]-col[keep,m])-y[keep]),90)<.85:
                    ids.append(int(m))
            score=span+len(ids)*1.7+.10*min(top[ids]-floor[ids])
            if best is None or score>best[0]:
                best=score,dict(channel=c,span=float(span),ids=ids,high=top[ids].tolist(),
                                floor=floor[ids].tolist(),tones=list(FREQ))
    return best[1] if best else None

# In live mode only. Profile frequencies, gains, order, and output routing stay unchanged.
# The ADC supplies 10 ms hops. Adjacent hops share a 20 ms tapered window.
# HID transactions never run on the audio callback.
class Detector:
    def __init__(self,rate,n,cal):
        self.n=n
        self.channel=cal['channel']
        self.high=np.asarray(cal['high'])
        self.floor=np.asarray(cal['floor'])
        self.ids=cal['ids']
        self.span=cal['span']
        self.kind=cal.get('kind','auto')
        if self.kind=='angle':
            # Measured knots: attenuation (dB) -> fractional level. Monotonic,
            # clamped at both ends, never extrapolated.
            knots=sorted(zip(cal['knot_att'],cal['knot_level']))
            self.katt=np.asarray([a for a,_ in knots],dtype=float)
            self.klev=np.asarray([v for _,v in knots],dtype=float)
        self.att=None
        # The Dec 21 trace showed 34-37 dB of coherent attenuation on
        # repeated descents. Limit the extra 3 dB to that measured profile.
        # Fresh calibrations continue to use their own measured range.
        self.extra=0.
        if (self.kind!='angle' and abs(self.span-30.994)<.005 and self.channel==0 and
                list(self.ids)==[2,4,0,1] and
                np.allclose(self.high,[-37.182,-33.905,-34.863,-37.940],atol=.01)):
            self.extra=3.
        self.need=max(2,len(self.ids)//2+1)
        self.x=np.zeros(2*n)
        self.first=True
        w=np.hanning(2*n)
        t=np.arange(2*n)/rate
        # 1 kHz is intentionally omitted from the noise estimate.
        tones=list(cal['freqs']) if cal.get('freqs') else [FREQ[i] for i in self.ids]
        freq=np.asarray(tones+list(BANDS[:-1]))
        self.k=(2*w/w.sum())*np.exp(-2j*np.pi*freq[:,None]*t)
        half=np.hanning(n)
        self.tail=(2*half/half.sum())*np.exp(-2j*np.pi*freq[:len(self.ids),None]*t[:n])
        self.hum=collections.deque(maxlen=200)
        self.khum=(2*w/w.sum())*np.exp(-2j*np.pi*1000*t) if self.kind=='angle' else None
        self.bad=-1
        self.last=None
        self.num=0
        self.prev=None
    def position(self,att):
        if self.kind=='angle':
            return float(np.interp(att,self.katt,self.klev))
        # Re-spread only the lowest four levels. Keep the rest identical.
        top=self.span*17/21
        if att>top:
            return max(0.,4*(self.span+self.extra-att)/(self.span+self.extra-top))
        return min(21.,21*(1-att/self.span))
    def step(self,stamp,x,flag):
        self.num+=1
        self.att=None
        gap=self.first or self.bad!=flag or stamp-self.last>.065
        self.first=False
        self.bad=flag
        self.last=stamp
        n=self.n
        if len(x)!=n:
            self.first=True
            self.prev=None
            return (stamp,self.num,None,'input-size',0.,0.,0.,())
        self.x[:n]=self.x[n:]
        self.x[n:]=x[:,self.channel]
        peak=float(np.max(np.abs(self.x)))
        if self.khum is not None: self.hum.append(20*np.log10(max(abs(self.khum@self.x),1e-9)))
        db=20*np.log10(np.maximum(np.abs(np.einsum('ij,j->i',self.k,self.x)),1e-9))
        vals=db[:len(self.high)]
        band=float(np.median(db[len(vals):]))
        att=self.high-vals
        # Use the measured off floor plus per-window out-of-band energy.
        # Require a coherent majority of the calibrated carriers. Never treat
        # silence or clipping as a low knob position.
        margin=vals-np.maximum(self.floor,band)
        good=(margin>=14.)&(att>=-1.8)
        a=np.sort(att[good])
        status='ok'
        raw=None
        if gap: status='input-gap'
        elif not peak<.98: status='clip'
        elif len(a)<self.need:
            status='over-range' if (att< -1.8).sum()>len(vals)-self.need else 'weak'
        else:
            if a[-1]-a[0]>1.8:
                widths=a[self.need-1:]-a[:len(a)-self.need+1]
                j=int(np.argmin(widths))
                a=a[j:j+self.need]
            if a[-1]-a[0]>1.8: status='disagree'
            else:
                # A partial window at cable removal can still contain all the
                # pilots. Require evidence in the trailing half as well.
                tail=20*np.log10(np.maximum(1e-9,np.abs(np.einsum('ij,j->i',self.tail,self.x[n:]))))
                if ((tail>=self.floor+10)&(tail>=vals-5)).sum()<self.need:
                    status='trailing-loss'
                else:
                    self.att=float(np.median(a))
                    raw=self.position(self.att)
        # One isolated reading cannot raise volume. Keep a fast attack for
        # continuous motion and short smoothing only near a steady position.
        p=None
        if raw is not None:
            if self.prev is None:
                status='settling'
            elif abs(raw-self.prev)>4.2:
                status='discontinuity'
            else:
                p=(self.prev+raw)*.5
        self.prev=raw
        return (stamp,self.num,p,status,peak,band,float(np.sort(margin)[-self.need]),tuple(vals))

def dual_cals(cal):
    """Game and Voice detector settings for live dual mode (loudness offsets applied)."""
    d=cal['dual']
    g={k:cal[k] for k in ('kind','channel','ids','floor','span','knot_att','knot_level')}
    g['high']=(np.asarray(cal['high'])+d['game_offset_db']).tolist()
    v=dict(kind='angle',channel=d['voice']['channel'],ids=d['voice']['ids'],freqs=d['voice']['freqs'],
           floor=d['voice']['floor'],span=max(d['voice']['knot_att']),knot_att=d['voice']['knot_att'],
           knot_level=d['voice']['knot_level'])
    v['high']=(np.asarray(d['voice']['high'])+d['voice_offset_db']).tolist()
    return g,v

class DualDetector:
    """Two tone sets through the same big dial. The small dial keeps one channel at full in
    each half (measured Dec 21: Game full from the Game end to the centre, Voice full from the
    centre to the Voice end). Big dial = reading of the set whose half the small dial is in.
    Small dial side = Game attenuation minus Voice attenuation, each against its own full level.
    The set not in use plays quietly near full volume (headroom) and louder lower down, so the
    small dial can always be read."""
    def __init__(self,rate,n,cal):
        gc,vc=dual_cals(cal)
        d=cal['dual']
        self.g=Detector(rate,n,gc); self.v=Detector(rate,n,vc)
        self.hiG=np.asarray(self.g.high,float); self.hiV=np.asarray(self.v.high,float)
        self.peak={'headset':(d['game_peak'],d['voice_peak']),'speakers':(d['voice_peak'],d['game_peak'])}
        self.n=n; self.extra=0.; self.hum=self.g.hum
        self.side=collections.deque(maxlen=200)
        self.d=(None,None)
        self.apply=None              # set by Audio: plays the current mode and tier
        self.mode='headset'; self.tier=0
        self.until=-1.; self.vuntil=-1.; self.tchange=-10.; self.upsince=None; self.dark=None
        self.est=None; self.black=None; self.dawn=(-9.,21.)
        self.set_mode('headset',-1.)
    def amin(self,tier,mode=None):
        pa,pi=self.peak[mode or self.mode]
        return max(0.,20*np.log10((pa+pi*10**(TIERS[tier]/20))/HEADROOM))
    def _levels(self):
        quiet=TIERS[self.tier]
        self.g.high=self.hiG if self.mode=='headset' else self.hiG+quiet
        self.v.high=self.hiV if self.mode=='speakers' else self.hiV+quiet
        if self.apply: self.apply(self.mode,self.tier)
    def set_mode(self,mode,now):
        self.mode=mode; self.tier=0
        self._levels()
        for det in (self.g,self.v):
            det.prev=None; det.first=True
        self.side.clear()
        self.until=now+SWITCH_S; self.tchange=now; self.upsince=None; self.dark=None
    def set_tier(self,tier,now):
        if tier==self.tier: return
        self.tier=tier
        self._levels()
        other=self.v if self.mode=='headset' else self.g
        other.prev=None
        self.vuntil=now+SWITCH_S; self.tchange=now; self.upsince=None
    @staticmethod
    def bound(det,row):
        # Lowest attenuation the set could have while unreadable (it would have been read otherwise).
        return float(np.median(det.high)-(max(float(np.median(det.floor)),row[5])+14.))
    def _tiers(self,stamp,ag,av,clip):
        if clip:
            self.set_tier(0,stamp); return
        quietv=self.mode=='headset'
        oa=av if quietv else ag            # the quiet set's reading
        if stamp<self.vuntil: oa=None
        aa=ag if quietv else av
        vals=[x for x in (aa,oa) if x is not None]
        if vals and self.black is not None:
            if stamp-self.black>=.15:          # out of silence: at which volume did the tones come back?
                det=(self.g if quietv else self.v) if aa is not None else (self.v if quietv else self.g)
                self.dawn=(stamp,float(np.interp(aa if aa is not None else oa,det.katt,det.klev)))
            self.black=None
        elif not vals and self.black is None: self.black=stamp
        if not vals:
            # Neither set readable: nothing is loud. Try the quiet set louder, one step at a time.
            if self.dark is None: self.dark=stamp
            if stamp-self.dark>.5 and self.tier<len(TIERS)-1 and stamp-self.tchange>.5:
                self.set_tier(self.tier+1,stamp); self.dark=stamp
            return
        self.dark=None
        est=min(vals); self.est=est
        if est<self.amin(self.tier)+TIER_DOWN:
            t=self.tier
            while t>0 and est<self.amin(t)+TIER_DOWN: t-=1
            self.set_tier(t,stamp); return
        if self.tier<len(TIERS)-1 and est>=self.amin(self.tier+1)+TIER_UP and stamp-self.tchange>.5:
            if self.upsince is None: self.upsince=stamp
            if stamp-self.upsince>=.1: self.set_tier(self.tier+1,stamp)
        else: self.upsince=None
    def step(self,stamp,x,flag):
        rg=self.g.step(stamp,x,flag); ag=self.g.att
        rv=self.v.step(stamp,x,flag); av=self.v.att
        quiet=self.v if self.mode=='headset' else self.g
        qrow=rv if self.mode=='headset' else rg
        if stamp<self.vuntil:
            if quiet is self.v: av=None
            else: ag=None
        self._tiers(stamp,ag,av,rg[3]=='clip' or rv[3]=='clip')
        lo=hi=None
        bad=('input-gap','input-size','clip')
        if stamp>=max(self.vuntil,self.until):
            if ag is not None and av is not None: lo=hi=ag-av
            elif ag is not None and rv[3] not in bad: lo,hi=-1e9,ag-self.bound(self.v,rv)
            elif av is not None and rg[3] not in bad: lo,hi=self.bound(self.g,rg)-av,1e9
        if lo is not None: self.side.append((stamp,lo,hi))
        self.d=(lo,hi)
        row=rg if self.mode=='headset' else rv
        if stamp<self.until:
            return (row[0],row[1],None,'switching',*row[4:])
        lim=self.half(self.g if self.mode=='headset' else self.v)
        if lo is not None and ((self.mode=='headset' and lo>lim) or (self.mode=='speakers' and hi<-lim)):
            # The small dial is past the centre: the active channel is fading, not the big dial. Hold.
            # (Also replaces 'weak', so a fade-out caused by the small dial never sets 0.)
            return (row[0],row[1],None,'other-half',*row[4:])
        return row
    @staticmethod
    def half(det):
        """How far the active channel may dip before the reading is refused: at most 0.35 of a
        volume step at the current dial position (the top of the dial has few dB per step)."""
        if det.att is None: return HALF_DB
        j=int(np.clip(np.searchsorted(det.katt,det.att)-1,0,len(det.katt)-2))
        per=(det.katt[j+1]-det.katt[j])/max(det.klev[j]-det.klev[j+1],1e-6)
        return float(min(HALF_DB,max(.25,.35*per)))
    def rose(self,now):
        """Did the big dial come up from 0 just now? Then the small dial may have been moved while silent."""
        return now-self.dawn[0]<=1.5 and self.dawn[1]<=3.
    def decide(self,now):
        rec=[(lo,hi) for t,lo,hi in list(self.side) if now-t<=SIDE_S]
        if len(rec)<.6*SIDE_S/.010: return None
        if all(lo>SIDE_DB for lo,_ in rec): return 'speakers'
        if all(hi<-SIDE_DB for _,hi in rec): return 'headset'
        return None

class Ends:
    """The silent end of the big dial. Below 0 there are no tones to read, so a quick turn can go in
    or out of there between two readings. This says when the dial went to 0 and when it comes back.
    Silence alone never counts: the last readings must be at 0, or falling fast enough to get there
    within a tenth of a second. (Pulling the lead out in that same instant looks identical. The volume
    then goes to 0, which is safe, and follows the dial again once the lead is back.)"""
    QUIET=('weak','disagree','settling','trailing-loss')
    def __init__(self):
        self.d=collections.deque(maxlen=12); self.low=False
    def feed(self,stamp,p,status):
        if p is not None:
            rise=self.low and p<=4.
            self.low=False
            if self.d and stamp-self.d[-1][0]>.06: self.d.clear()
            self.d.append((stamp,p))
            return 'rise' if rise else None
        if status not in self.QUIET:             # a small-dial move, a clip or a gap says nothing about 0
            self.d.clear(); self.low=False
            return None
        if not self.d or stamp-self.d[-1][0]<.15: return None
        t1,last=self.d[-1]
        d=[(t,v) for t,v in self.d if t1-t<=.035]
        self.d.clear()
        rate=(d[0][1]-last)/max(t1-d[0][0],1e-3)
        falling=len(d)>=4 and all(b[1]<=a[1]+.1 for a,b in zip(d,d[1:])) and rate>=20. and last<=rate*.10
        if last<=ZERO_P or falling:
            self.low=True
            return 'zero'
        return None

class Blend:
    """The dial and the volume disagree: after a switch between headset and speakers, or after the A50's own
    wheel. Every turn still works at once and always goes the way of the hand. The volume moves a little
    slower than the hand when that takes it further from the dial's mark, a little faster when it brings it
    closer, so the two meet as you turn and from then on they are the same. Nothing moves while the hand
    is still, and the volume never rises faster than twice the hand."""
    def __init__(self,stamp,p,vol,settle=0.):
        self.calm=stamp+settle       # tones that have just come back swell for a moment: that is no turn
        self.way=0; self.at=self.p0=float(p); self.q=self.q0=float(vol); self.gap0=self.q-self.p0
        self.rate=1.; self.full=False; self.seen=(stamp,p); self.track=collections.deque()
    @property
    def stuck(self):
        """Turned right up, and still not at full volume: only a turn back down can fix that."""
        return self.full and self.q<20.
    def start(self,way,q):
        self.way=way; self.p0=self.at; self.q0=self.q=float(q); self.gap0=self.q0-self.p0; p=self.p0; q=self.q0
        if way>0: self.rate=max(LEAST,min(SLOW,(21.-q)/max(21.-p,.5))) if q>p else max(FAST,min(UPMAX,(21.-q)/max(21.-p,.5)))
        else: self.rate=max(LEAST,min(SLOW,q/max(p,.5))) if q<p else max(FAST,min(DOWNMAX,q/max(p,.5)))
        self.full=False
    def feed(self,stamp,p,vol):
        """p: where the dial is. vol: the volume now. Gives the volume to set, and whether they have met."""
        dt=stamp-self.seen[0]
        if dt>.15 or abs(p-self.seen[1])>3.: self.__init__(stamp,p,vol,.15); return self.q,False    # not a turn we saw
        self.seen=(stamp,p)
        if stamp<self.calm: self.at=p; return self.q,False
        t=self.track; t.append((stamp,p))
        while stamp-t[0][0]>.31: t.popleft()
        if self.way==0:
            d=p-self.at
            if abs(d)<PLAY:
                self.at+=d*min(1.,dt/20.)            # the reading may drift over an afternoon; a hand never turns that slowly
                return self.q,False
            self.start(1 if d>0 else -1, self.q if abs(self.q-vol)<1. else vol)
        elif (self.at-p)*self.way>PLAY: self.start(-self.way,vol)
        elif stamp-t[0][0]>=.25 and max(v for _,v in t)-min(v for _,v in t)<=.25:
            self.at=sum(v for _,v in t)/len(t); self.way=0
            return self.q,False
        self.at=max(self.at,p) if self.way>0 else min(self.at,p)
        self.q=max(0.,min(21.,self.q0+self.way*self.rate*abs(self.at-self.p0)))
        if self.way>0 and self.at>=20.4: self.full=True
        gap=self.q-self.at
        return self.q, abs(gap)<=.25 or gap*self.gap0<=0

class Control:
    """No queue. Each ADC reading supersedes the previous requested position."""
    def __init__(self,actual,fade=False):
        # fade=True (measured profiles only): a fast, observed turn down that runs
        # into the quiet stop may finish at 0 after the pilot fades. Never upward,
        # never from silence alone, never after an abrupt loss.
        self.fade=fade
        self.ends=Ends()
        self.owned=False; self.near=NEAR; self.back=-1.
        self.reset(actual)
    def rise0(self,now):
        """The dial was at 0 a moment ago (nobody could hear this volume), so it counts from 0."""
        self.from0=now+1.5
    @property
    def apart(self): return self.mix is not None and not self.owned
    def pause(self,now):
        """The readings stopped for a moment (a busy PC). Nobody touched the volume, so if the dial
        was in control it carries on, provided they are back within a second."""
        back=now+CARRY_S if self.owned else self.back
        self.reset(self.actual)
        self.back=back
    def reset(self,actual,wheel=False):
        if wheel: self.near=NEAR_WHEEL
        elif self.owned: self.near=NEAR
        self.back=-1.
        self.high0=False                 # since then, has the dial been seen above 0?
        self.from0=-1.; self.mix=None
        self.fade_until=-1.
        self.descent=collections.deque(maxlen=40)
        self.actual=actual
        self.goal=actual
        self.owned=False
        self.prev=None
        self.last=None
        self.confirmed=0
        self.slow=False
        self.zero_until=-1.
        self.last_write=-100.
        self.pending=0
        self.history=collections.deque(maxlen=16)
        self.rest=collections.deque(maxlen=40)
        self.park=None
        self.seq=-1
        self.gap=False
        self.mode='match'
    def feed(self,sample):
        stamp,seq,p=sample[:3]
        if self.seq==seq: return
        self.seq=seq
        end=self.ends.feed(stamp,p,sample[3]) if ZERO_SYNC and self.fade else None
        if p is None:
            if self.fade and not self.gap:
                d=[v for t,v in self.descent if stamp-t<=.25]
                if (self.owned and sample[3] in ('weak','disagree','settling') and self.actual>=1 and
                        len(d)>=2 and d[-1]<=2. and max(b-a for a,b in zip(d,d[1:]))<=.3 and
                        (d[0]-d[-1]>=.8 or d[-1]<=.3)):
                    self.fade_until=stamp+1.2
            if sample[3] not in ('weak','disagree','settling'): self.fade_until=-1.
            self.descent.clear()
            self.gap=True
            if sample[3] not in ('weak','disagree','settling'): self.zero_until=-1.
            self.history.clear()
            self.rest.clear()
            self.park=None
            self.pending=0
            self.goal=self.actual
            self.mode='hold'
            self.confirmed=0
            if end=='zero' and (self.owned or self.high0):
                self.owned=True; self.mix=None
                if self.actual>=1: self.fade_until=stamp+1.2
            return
        silent=self.gap or self.last is None
        # Forget old acceleration and endpoint evidence when the hand
        # has stopped or started moving away from minimum.
        if stamp-self.last_write>.32: self.confirmed=0
        if p>.30: self.zero_until=-1.
        if p>.30: self.fade_until=-1.
        self.descent.append((stamp,p))
        old=self.prev
        elapsed=stamp-self.last if self.last is not None else 0.
        self.last=stamp
        # Stick near a stationary quantisation boundary without smoothing
        # large motion. Discard the quiet window as soon as a turn is clear.
        h=self.history
        if elapsed>.065: h.clear()
        while h and stamp-h[0][0]>.110: h.popleft()
        h.append((stamp,p))
        center=sum(v for _,v in h)/len(h)
        span=max(v for _,v in h)-min(v for _,v in h)
        # For definite motion follow the fast estimate. Near a stationary
        # position suppress boundary chatter with a wider Schmitt band.
        fast=(span>=.78 or abs(p-center)>.49)
        if not fast: p=center
        else: p=.80*p+.20*h[-2][1] if len(h)>1 else p
        # Repetitive small ripple at a level boundary is not a series of
        # deliberate reversals. Lock to the centre after 240 ms; a real
        # one-level turn leaves this band immediately.
        rest=self.rest
        if elapsed>.065:
            rest.clear()
            self.park=None
        rest.append((stamp,h[-1][1]))
        while rest and stamp-rest[0][0]>.31: rest.popleft()
        if self.park is None and stamp-rest[0][0]>.24:
            top=max(v for _,v in rest)
            bottom=min(v for _,v in rest)
            midpoint=(top+bottom)*.5
            if top-bottom<1.06 and abs(midpoint-self.actual)<.59 and abs(center-midpoint)<.16:
                self.park=midpoint
        if self.park is not None:
            if abs(h[-1][1]-self.park)>.57 or abs(center-self.park)>.24:
                rest.clear()
                self.park=None
                fast=True
                p=h[-1][1]
            else:
                p=self.park
                fast=False
        self.prev=p
        # Positions are absolute, including after slow USB acknowledgements.
        # Never rebase one physical position onto an unrelated A50 volume.
        if self.gap or elapsed>.075 or (old is not None and abs(p-old)>4.2):
            self.gap=False
            self.pending=0
            self.goal=self.actual
            self.confirmed=0
            if not self.owned or elapsed>.30 or old is None or abs(p-old)>3.0:
                self.owned=False
                old=None
        if end=='rise': old=0.                   # it was resting at 0, so this turn started there
        if p>=OFF_0: self.high0=True
        if not self.owned:
            self.mode='match'
            # In step again when the dial passes the current level, or is turned down to 0 (that can only make
            # things quieter, so it is always safe). Resting at 0 is not enough: the A50's own wheel must
            # still be able to turn the sound up. The A50 has whole steps and the dial does not, so a dial
            # resting beside the current step is in step already. Until then: Blend.
            zero=ZERO_SYNC and (p<=ZERO_P and self.high0 or stamp<=self.from0)
            carry=ZERO_SYNC and self.fade and stamp<=self.back
            still=[v for _,v in rest] if ZERO_SYNC and self.fade and rest and stamp-rest[0][0]>=.2 else None
            beside=still is not None and max(still)-min(still)<=.3 and abs(center-self.actual)<=self.near
            if ((old is None or not min(old,p)-.25<=self.actual<=max(old,p)+.25)
                    and not zero and not carry and not beside):
                if not (ZERO_SYNC and self.fade): return
                if self.mix is None: self.mix=Blend(stamp,0. if end=='rise' else p,self.actual,.15 if silent and end!='rise' else 0.)
                q,met=self.mix.feed(stamp,p,self.actual)
                if not met:
                    self.mode='blend'; self.pending=0; self.goal=self.actual; way=self.mix.way
                    if way and (q-self.actual)*way>=.5:
                        self.goal=max(0,min(21,int(q+.5) if way>0 else math.ceil(q-.5)))
                    return
            self.owned=True; self.near=NEAR; self.back=self.from0=-1.; self.mix=None
        target=p
        self.mode='tracking'
        delta=target-self.actual
        threshold=.60 if fast else .713
        way=1 if delta>=threshold else -1 if delta<=-threshold else 0
        prior=self.pending
        self.pending=way
        self.goal=self.actual
        if not way: return
        # Switching between the quiet and fast filters must never reverse
        # a turn unless the newest observed position agrees.
        if (h[-1][1]-self.actual)*way<.48: return
        if abs(delta)<.88 and way!=prior and not fast: return
        # If already behind a reversal, stop driving in the old direction.
        if old is not None and (p-old)*way<-.26: return
        self.goal=max(0,min(21,int(target+.5)))
        # A full turn down can reach the measured minimum while the headset
        # is still replying. Keep ONLY a verified zero for up to 180 ms.
        # Require four actual, consecutive low measurements on a descent.
        if (self.goal==0 and self.confirmed==-1 and 1<=self.actual<=3
                and len(h)>=4 and all(v<=.25 for _,v in list(h)[-4:])):
            self.zero_until=stamp+.180
    def command(self):
        if self.goal==self.actual:return None
        way=1 if self.goal>self.actual else -1
        step=1
        if self.goal==0 and self.actual<=3 and self.zero_until>=monotonic():
            return 0
        if self.goal==0 and self.fade_until>=monotonic():
            return 0
        # Only accelerate an established turn after acknowledgement. The
        # first command after pickup, reversal or signal loss is a single step.
        # With a fast device there is no need to skip intermediate levels.
        if self.slow and self.confirmed==way and self.history:
            recent=[v for t,v in self.history if t>=self.last-.045]
            if len(recent)>=3 and min((v-self.actual)*way for v in recent)>=1.65:
                step=2 if way>0 else 3
        return self.actual+way*min(step,abs(self.goal-self.actual))

# =====================================================================
# Speaker mode: Windows default output and the speakers' own volume (only these).
# =====================================================================
_COM=[]   # every Windows audio object stays referenced while running

_API=[]
def win_api():
    if _API: return _API[0]                     # made once: it is asked for all day
    from ctypes import cast, POINTER, c_wchar_p, c_int, c_void_p, c_longlong
    from comtypes import CLSCTX_ALL, GUID, IUnknown, COMMETHOD
    try: from ctypes import HRESULT
    except ImportError: from comtypes import HRESULT
    import comtypes.client
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
    class IPolicyConfig(IUnknown):
        # Undocumented but long-standing Windows interface used to set the default device.
        _iid_=GUID('{f8679f50-850a-41cf-9c72-430f290290c8}')
        _methods_=[
            COMMETHOD([],HRESULT,'GetMixFormat',(['in'],c_wchar_p),(['out'],POINTER(c_void_p))),
            COMMETHOD([],HRESULT,'GetDeviceFormat',(['in'],c_wchar_p),(['in'],c_int),(['out'],POINTER(c_void_p))),
            COMMETHOD([],HRESULT,'ResetDeviceFormat',(['in'],c_wchar_p)),
            COMMETHOD([],HRESULT,'SetDeviceFormat',(['in'],c_wchar_p),(['in'],c_void_p),(['in'],c_void_p)),
            COMMETHOD([],HRESULT,'GetProcessingPeriod',(['in'],c_wchar_p),(['in'],c_int),(['out'],POINTER(c_longlong)),(['out'],POINTER(c_longlong))),
            COMMETHOD([],HRESULT,'SetProcessingPeriod',(['in'],c_wchar_p),(['in'],POINTER(c_longlong))),
            COMMETHOD([],HRESULT,'GetShareMode',(['in'],c_wchar_p),(['out'],POINTER(c_void_p))),
            COMMETHOD([],HRESULT,'SetShareMode',(['in'],c_wchar_p),(['in'],c_void_p)),
            COMMETHOD([],HRESULT,'GetPropertyValue',(['in'],c_wchar_p),(['in'],c_void_p),(['out'],POINTER(c_void_p))),
            COMMETHOD([],HRESULT,'SetPropertyValue',(['in'],c_wchar_p),(['in'],c_void_p),(['in'],c_void_p)),
            COMMETHOD([],HRESULT,'SetDefaultEndpoint',(['in'],c_wchar_p,'wszDeviceId'),(['in'],c_int,'eRole')),
            COMMETHOD([],HRESULT,'SetEndpointVisibility',(['in'],c_wchar_p),(['in'],c_int)),
        ]
    _API.append(dict(cast=cast,POINTER=POINTER,CLSCTX_ALL=CLSCTX_ALL,GUID=GUID,client=comtypes.client,
                     AU=AudioUtilities,IVol=IAudioEndpointVolume,IPolicyConfig=IPolicyConfig))
    return _API[0]

def render_devices(w):
    enum=w['AU'].GetDeviceEnumerator(); _COM.append(enum)
    coll=enum.EnumAudioEndpoints(0,1); _COM.append(coll)       # active playback devices
    out=[]
    for i in range(coll.GetCount()):
        dev=coll.Item(i); _COM.append(dev)
        try:
            wrap=w['AU'].CreateDevice(dev); _COM.append(wrap)
            out.append((dev.GetId(),wrap.FriendlyName or '?',dev))
        except Exception: pass
    return out

class WinAudio:
    def __init__(self,cfg):
        self.w=w=win_api(); self.cfg=cfg
        devs={i:(n,d) for i,n,d in render_devices(w)}
        # The A50's own output disappears while its base station is on the PS5. The speakers do not need it.
        for mode in ('speakers',):
            if cfg[mode]['id'] not in devs: raise RuntimeError(f"{cfg[mode]['name']} not found. Plug it in, or run --devices again.")
        raw=devs[cfg['speakers']['id']][1].Activate(w['IVol']._iid_,w['CLSCTX_ALL'],None); _COM.append(raw)
        self.vol=w['cast'](raw,w['POINTER'](w['IVol'])); _COM.append(self.vol)
        self.pc=w['client'].CreateObject(w['GUID']('{870af99c-171d-4f9e-af0d-e63df40c2bc9}'),interface=w['IPolicyConfig'])
        _COM.append(self.pc)
    def get(self):
        return 21.*float(self.vol.GetMasterVolumeLevelScalar())
    def set(self,q):
        self.vol.SetMasterVolumeLevelScalar(float(max(0.,min(1.,q/21.))),None)
    def set_default(self,mode):
        for role in (0,1):          # console and multimedia; the communications device is left alone
            self.pc.SetDefaultEndpoint(self.cfg[mode]['id'],role)

_READY={}
def output_ready(ident):
    """Is this playback device there and plugged in? Asks one kept object, so it can be asked all day."""
    try:
        if 'enum' not in _READY: _READY['enum']=win_api()['AU'].GetDeviceEnumerator()
        if ident not in _READY: _READY[ident]=_READY['enum'].GetDevice(ident)
        return _READY[ident].GetState()==1
    except Exception:
        _READY.clear()                          # start afresh next time
        return False

def output_state(ident,keep={}):
    """Windows' own word on a playback device: 1 = plugged in, 8 = nothing in the jack, 4 = gone, 2 = disabled.
    None = no answer. For one thread only: it keeps its own objects."""
    try:
        if 'enum' not in keep: keep['enum']=win_api()['AU'].GetDeviceEnumerator()
        if ident not in keep: keep[ident]=keep['enum'].GetDevice(ident)
        return int(keep[ident].GetState())
    except Exception:
        keep.clear(); return None

def capture_volume(name_part='line in'):
    """The volume control of the Realtek Line In, or None. Only ever read."""
    w=win_api()
    enum=w['AU'].GetDeviceEnumerator(); _COM.append(enum)
    coll=enum.EnumAudioEndpoints(1,1); _COM.append(coll)       # active recording devices
    for i in range(coll.GetCount()):
        dev=coll.Item(i); _COM.append(dev)
        wrap=w['AU'].CreateDevice(dev); _COM.append(wrap)
        n=(wrap.FriendlyName or '').casefold()
        if name_part in n and 'realtek' in n:
            raw=dev.Activate(w['IVol']._iid_,w['CLSCTX_ALL'],None); _COM.append(raw)
            v=w['cast'](raw,w['POINTER'](w['IVol'])); _COM.append(v)
            return v
    return None

def capture_level(name_part='line in'):
    """Windows recording level of the Realtek Line In (0-100), or None. Read only."""
    try:
        v=capture_volume(name_part)
        return None if v is None else round(100*float(v.GetMasterVolumeLevelScalar()))
    except Exception:
        return None

def line_in_level():
    if os.name!='nt': return None
    return capture_level()

def ps5_wait(stop,status=None):
    """PS5 mode: the AIWA is plugged into the MixAmp's headphone jack, so the MixAmp is a normal
    amp again. Play no tones at all (they would go straight into the speakers) and touch nothing:
    wait until PS5 mode is switched off."""
    log('PS5 mode: tones off. Plug the speakers into the MixAmp headphone jack; its big dial is the volume.')
    if status is not None:
        status.update(mode='ps5',msg='PS5 mode: tones off. Speakers on the MixAmp headphone jack; the big dial is their volume.',level=None)
    while PS5.exists() and not stop():
        sleep(.1)
    log('PS5 mode off. Put the MixAmp-to-PC cable back in the MixAmp headphone jack. Tones back on.')

def passthrough(stop,status=None):
    """PS5 mode: Line In straight to the speakers chosen in --devices. No tones, no Windows changes.
    Runs until PS5 mode is switched off or stop() is true."""
    import queue
    cfg=json.loads(MODES.read_text()) if MODES.exists() else None
    api=next(i for i,h in enumerate(sd.query_hostapis()) if 'WASAPI' in h['name'])
    devs=list(enumerate(sd.query_devices()))
    ins=[(i,d) for i,d in devs if d['hostapi']==api and d['max_input_channels'] and 'line in' in d['name'].casefold() and 'realtek' in d['name'].casefold()]
    want=(cfg['speakers']['name'] if cfg else 'Speakers (Realtek').casefold()
    outs=[(i,d) for i,d in devs if d['hostapi']==api and d['max_output_channels']>=2 and
          (d['name'].casefold()==want or d['name'].casefold().startswith(want[:24]))]
    if len(ins)!=1 or not outs: raise RuntimeError('PS5 mode: Line In or the speakers not found.')
    (ii,i),(oi,o)=ins[0],outs[0]
    rate=int(i['default_samplerate'])
    if int(o['default_samplerate'])!=rate: raise RuntimeError('PS5 mode: Line In and speakers use different sample rates.')
    ch=min(2,i['max_input_channels'])
    buf=collections.deque(); lock=Lock(); keep=int(.06*rate)   # never more than 60 ms queued
    state=dict(n=0)
    def rec(x,n,t,st):
        with lock:
            buf.append(x[:,:ch].copy()); state['n']+=len(x)
            while state['n']>keep and len(buf)>1:
                state['n']-=len(buf.popleft())
    def ply(out,n,t,st):
        out.fill(0); got=0
        with lock:
            while got<n and buf:
                b=buf[0]; k=min(n-got,len(b))
                out[got:got+k,:ch]=b[:k]
                if ch==1 and out.shape[1]>1: out[got:got+k,1]=b[:k,0]
                got+=k; state['n']-=k
                if k==len(b): buf.popleft()
                else: buf[0]=b[k:]
        clean(out,n)
    # PS5 sound arrives weak: boost it, with a soft limiter so it never crackles.
    # Nothing is gated or removed: every bit of game sound passes.
    boost=10**(PS5_BOOST_DB/20)
    def clean(out,n):
        x=out[:n]
        x*=boost
        np.tanh(x,out=x)
    s_in=sd.InputStream(device=ii,channels=ch,samplerate=rate,blocksize=round(rate*.005),latency='low',dtype='float32',callback=rec)
    s_out=sd.OutputStream(device=oi,channels=o['max_output_channels'],samplerate=rate,blocksize=round(rate*.005),latency='low',dtype='float32',callback=ply)
    log(f"PS5 mode: {i['name']} plays straight to {o['name']}. Tones off.")
    if status is not None: status.update(mode='ps5',msg='PS5 mode: the big dial is a normal volume knob',level=None)
    s_in.start(); s_out.start()
    try:
        while PS5.exists() and not stop():
            sleep(.1)
            if not (s_in.active and s_out.active): raise RuntimeError('PS5 mode: audio stopped')
    finally:
        for s_ in (s_in,s_out):
            try: s_.close()
            except Exception: pass
    log('PS5 mode off. Tones back on: turn the big dial through the current volume once.')

def setup_devices():
    deps(False)
    from importlib.util import find_spec
    missing=[p for m,p in (('pycaw','pycaw'),('comtypes','comtypes')) if not find_spec(m)]
    if missing: subprocess.run([sys.executable,'-m','pip','install','--only-binary=:all:',*missing],check=True)
    w=win_api()
    devs=render_devices(w)
    if len(devs)<2: raise RuntimeError('Fewer than two playback devices found. Plug the AIWA speakers into the green jack.')
    log('Playback devices:')
    for k,(i,n,_) in enumerate(devs,1): log(f'  {k}. {n}')
    def pick(text):
        while True:
            a=prompt(text).strip()
            if a.isdigit() and 1<=int(a)<=len(devs): return devs[int(a)-1]
            log('Type one of the numbers above.')
    h=pick('Number of your A50 headset output (what you listen to in headset mode): ')
    sp=pick('Number of your AIWA speakers output (green jack): ')
    if h[0]==sp[0]: raise RuntimeError('Headset and speakers must be different devices.')
    if 'mixamp' in sp[1].casefold() or 'mixamp' in h[1].casefold():
        raise RuntimeError('Do not pick a MixAmp device; the MixAmp only carries the measuring tones now.')
    cfg=dict(headset=dict(id=h[0],name=h[1]),speakers=dict(id=sp[0],name=sp[1]))
    MODES.write_text(json.dumps(cfg,indent=1))
    log(f"Saved: headset = {h[1]}; speakers = {sp[1]}.")
    log('Small dial on the Game side = headset. Small dial on the Voice side = speakers.')

class Speaker:
    """Speaker mode: the big dial sets the AIWA speakers' Windows volume. Same rules as the
    headset: pick up before taking over, follow at fine resolution, hold on lost signal,
    an outside change (keyboard keys) releases control until the dial passes it again."""
    def __init__(self,win):
        self.win=win; self.reset()
    def reset(self):
        self.owned=False; self.prev=None; self.last_set=None; self.seq=-1; self.last_write=-1.
        self.near=.6                 # this close (3% of the volume) counts as in step already
        self.high0=False             # has the dial been seen above 0?
        self.from0=-1.; self.mix=None
        self.hist=collections.deque(maxlen=3); self.desc=collections.deque(maxlen=40); self.last_poll=-1.; self.ends=Ends()
        self.msg=self.say(self.win.get()) if ZERO_SYNC else 'Speakers: turn the big dial down to 0 to take over.'
    def say(self,q): return f'Speakers {round(100*q/21)}%'
    def rise0(self,now): self.from0=now+1.5
    @property
    def apart(self): return self.mix is not None and not self.owned
    def feed(self,sample):
        stamp,seq,p,status=sample[:4]
        if seq<=self.seq: return
        self.seq=seq
        end=self.ends.feed(stamp,p,status) if ZERO_SYNC else None
        if p is None:
            d=[v for t,v in self.desc if stamp-t<=.25]
            if (self.owned and status in ('weak','disagree','settling') and len(d)>=2 and d[-1]<=2. and
                    max(b-a for a,b in zip(d,d[1:]))<=.3 and (d[0]-d[-1]>=.8 or d[-1]<=.3)):
                self.put(0.,stamp)
            self.desc.clear(); self.hist.clear(); self.prev=None
            if end=='zero' and (self.high0 or self.owned and self.last_set!=0.): self.owned=True; self.mix=None; self.put(0.,stamp)
            return
        if end=='rise': self.prev=0.
        self.desc.append((stamp,p)); self.hist.append(p)
        q=float(np.median(self.hist))
        if q>=OFF_0: self.high0=True
        if not self.owned:
            cur=self.win.get()
            if (self.prev is not None and min(self.prev,q)-self.near<=cur<=max(self.prev,q)+self.near) or q<=ZERO_P and self.high0 or stamp<=self.from0:
                self.owned=True; self.last_set=cur; self.mix=None; self.from0=-1.
            elif not ZERO_SYNC:
                self.prev=q
                self.msg=f'Speakers {round(100*cur/21)}%: turn the big dial down to 0 to take over.'
                return
            else:
                if self.mix is None:
                    self.mix=Blend(stamp,0. if end=='rise' else q,cur,.15 if self.prev is None else 0.); self.last_set=cur; self.near=.25; self.msg=self.say(cur)
                v,met=self.mix.feed(stamp,q,self.last_set)
                self.prev=q
                if met: self.owned=True; self.mix=None
                else:
                    if self.mix.way and abs(v-self.last_set)>=.12 and stamp-self.last_write>=.02 and not self.moved(): self.put(v,stamp)
                    if self.mix is not None and self.mix.stuck: self.msg=self.say(self.last_set)+': turn the big dial down to 0 to take over.'
                    return
        self.prev=q
        if (self.last_set is None or abs(q-self.last_set)>=.12) and stamp-self.last_write>=.02:
            if self.last_set is None or not self.moved(): self.put(q,stamp)
    def put(self,q,stamp):
        self.win.set(q); self.last_set=q; self.last_write=stamp
        self.msg=self.say(q)
    def poll(self,now):
        if now-self.last_poll<.25: return
        self.last_poll=now
        self.moved()
    def moved(self):
        """Has something else (a volume key) changed the volume? Then the dial lets go. Looked at before
        every change too, so the dial never writes over a key press it has not noticed yet."""
        if not (self.owned or self.mix) or self.last_set is None: return False
        cur=self.win.get()
        if abs(cur-self.last_set)<=.3: return False
        self.owned=False; self.mix=None; self.prev=None; self.high0=False; self.near=.25      # so one press (2%) is never undone
        self.msg=self.say(cur) if ZERO_SYNC else 'Speaker volume changed elsewhere. Turn the big dial through it to take over.'
        return True

def ask(device):
    # This handle remains open. Discard unsolicited and queued old replies
    # before issuing a fresh query. Positive timeouts in _read are bounded.
    for _ in range(32):
        if not device.read(64): break
    else: raise RuntimeError('Busy USB input queue')
    return _read(device)

class HeadsetGone(Exception):
    """The A50 base station is not there, or does not answer."""

class Watch:
    """Works out why there is no clear reading. 'cable': the tones stopped dead while the dial was up.
    'tones': they come back strong but wrong, as after a press on EQ or Dolby. Silence that began with the
    dial at 0, or running down to it, is simply 0. None: nothing to say."""
    ODD=('disagree','over-range','clip')
    def __init__(self,start): self.last=None; self.kind=None; self.since=start; self.start=start; self.seen=False
    def look(self,rows,now,level):
        rows=rows[-15:]
        if len(rows)<10: return None
        good=[x for x in rows if x[2] is not None]
        if good:
            self.last=good[-1][2]; self.seen=True; AFTER_PS5[0]=None
            if len(good)>=5: self.kind=None; return None
        n=len(rows); odd=sum(x[3] in self.ODD and (x[3]!='disagree' or x[6]>=20.) for x in rows); quiet=sum(x[3]=='weak' for x in rows)
        kind='tones' if odd>=.7*n else 'cable' if quiet>=.9*n else None
        if kind!=self.kind: self.kind=kind; self.since=now
        if kind=='tones': return 'tones' if now-self.since>=2. else None
        if kind!='cable': return None
        if not self.seen: return 'cable' if AFTER_PS5[0] is not None and now-self.start>=20. else None
        return 'cable' if now-self.since>=3. and self.last>1.5 and level else None

class Journal:
    """Last minute of numerical telemetry only. No audio or media contents."""
    def __init__(self):
        self.frames=collections.deque(maxlen=6000)
        self.recent=collections.deque(maxlen=80)
        self.actions=collections.deque(maxlen=16000)
        self.info={}
    def add(self,t,action,actual,goal,ms=0):
        self.actions.append((t,action,actual,goal,round(ms,1)))
    def save(self):
        if not self.frames: return
        import csv
        rows=list(self.frames)
        start=rows[0][0]
        name=Path(__file__).resolve().with_name('MixAmp-Calibrated-Trace.csv')
        def export(path):
            with path.open('w',newline='',encoding='utf-8') as f:
                writer=csv.writer(f)
                writer.writerow(['ms','position','signal','peak','band_db','margin_db','pilot_db','action','a50','goal','usb_ms'])
                writer.writerow([0,'','','','','','',json.dumps(self.info,separators=(',',':')),'','',''])
                combined=[(t,('' if p is None else round(p,3),status,round(peak,4),round(db,1),round(margin,1),
                              ' '.join(str(round(float(v),1)) for v in vals),'','','',''))
                          for t,_,p,status,peak,db,margin,vals in rows]
                combined.extend((t,('','','','','','',action,level,goal,ms))
                                 for t,action,level,goal,ms in self.actions if t>=start)
                for t,row in sorted(combined,key=lambda elem:elem[0]):
                    writer.writerow([round((t-start)*1000,2),*row])
        try: export(name)
        except OSError:
            name=ROOT/name.name
            export(name)
        log('Last minute of readings (no audio): '+str(name))

def live(a,cal):
    CURRENT['audio']=a; CURRENT['cal']=cal
    STATUS.update(mode='headset',msg='Starting',level=None)
    keys=('ids','span','high','floor','channel','tones')
    if cal.get('kind')=='angle': keys+=('kind','pilot','knot_att','knot_level','knot_theta','created')
    dual=bool(getattr(a,'dual',False))
    a.journal.info=dict(version='calibrated-2' if dual else 'calibrated-1',extra_low_db=a.detector.extra,
                        calibration={k:cal[k] for k in keys},rate=a.detector.n*100)
    if dual: a.journal.info['dual']=cal['dual']
    a.journal.recent.clear()
    win=spk=cfg=None
    if dual:
        try: cfg=json.loads(MODES.read_text()); cfg['speakers']['id'],cfg['headset']['id']
        except Exception as e: log(f'Pick the outputs again ({e}). Headset control carries on.'); cfg=None; dual=False
    def join():
        # The speakers' output only exists while they are plugged in. After PS5 mode they may come
        # back later than the headset, so this is tried again until it works.
        nonlocal win,spk,dual
        try:
            w=WinAudio(cfg); spk=Speaker(w); win=w; dual=True
            return True
        except Exception as e:
            dual=False
            return e
    if dual:
        e=join()
        if e is not True: log(f'Speaker mode waits for the speakers ({e}). Headset control carries on.')
    if getattr(a,'dual',False):
        a.set_mode('headset',monotonic())   # Voice tones still guard against small-dial moves
    else:
        a.hz=1
    sleep(.8)
    resume=None
    if not ZERO_SYNC:
        # Old rule, kept for the regression tests: do not start while the big dial reads full volume.
        # (A dial that is out of step never sets anything, at full or anywhere else, so waiting here
        # only left the small dial dead with nothing on screen.)
        told=False
        while True:
            valid=[r for r in list(a.journal.recent)[-12:] if r[2] is not None]
            if not valid or valid[-1][2]<20.6: break
            resume=valid[-1][1]
            if not told:
                log('The big dial is at maximum. Turn it down a little to start.')
                told=True
            if HALT.exists(): return
            if not a.alive(): raise RuntimeError('Audio stopped')
            sleep(.05)
    ref=[cal.get('hum_db') if cal.get('kind')=='angle' else None]
    def humcheck():
        # One soft check of Line In level against the measurement, using the 1 kHz hum.
        hums=list(getattr(a.detector,'hum',()))
        if ref[0] is None or len(hums)<60: return
        diff=float(np.median(hums[-60:]))-ref[0]
        ref[0]=None
        if abs(diff)>4:
            log(f'Note: the Line In background differs by {diff:+.0f} dB from the measurement. If the input level or '
                'lead changed, tracking may be off: run --measure again, or --rollback.')
    humcheck()
    if dual: log('Ready. Small dial: Game side = headset, Voice side = speakers. Ctrl+C to stop.')
    else: log('Ready. Move through the current headset level once. Ctrl+C to stop.')
    watch=Watch(monotonic()); known=[False]; away=[None]; spot=[None]     # away: since when the A50 has been missing
    route=[None,0.]              # the Windows output still to be switched to, and when to try again
    def run(d):
        # d is None while the A50 does not answer. The speakers carry on without it.
        nonlocal win,spk,dual
        def ask(d):
            if not soft: return globals()['ask'](d)
            try: return globals()['ask'](d)
            except Exception as e: raise HeadsetGone(str(e)) from None
        def send(d,msg):
            if not soft: return _send(d,msg)
            try: return _send(d,msg)
            except Exception as e: raise HeadsetGone(str(e)) from None
        if d is not None: d.set_nonblocking(1)
        core=Control(ask(d) if d is not None else 0,fade=cal.get('kind')=='angle')
        retry=monotonic()+1.+(min(4.,(monotonic()-away[0])/15.) if away[0] is not None else 0.)
        # A crossing before startup or an external adjustment cannot take control.
        def checkpoint():
            if a.latest is not None: core.seq=a.latest[1]-1
        checkpoint()
        if resume is not None and a.latest is not None and resume<=a.latest[1]:
            core.seq=resume-1
        a.journal.add(monotonic(),"start",core.actual,core.goal)
        nextcheck=monotonic()+.25
        last_sent=-100.
        expected=None
        last_shown=None
        last_log=-100.
        paused=None
        last_event=None
        def update():
            nonlocal paused
            row=a.latest
            if row is None or monotonic()-row[0]>.070 or monotonic()-a.outtime>.17:
                if not a.alive(): raise RuntimeError('Audio stopped')
                core.pause(monotonic())
                checkpoint()
                return False
            if row[1]>core.seq:
                # The audio callback runs during a USB read. Feed every
                # intervening sample in order, then act only on the newest.
                # A suspended or overflowing reader must wait for pickup.
                batch=list(a.journal.recent)
                if not batch or core.seq<batch[0][1]-1:
                    core.pause(monotonic())
                    checkpoint()
                    return False
                for sample in batch:
                    if sample[1]>core.seq: core.feed(sample)
                row=batch[-1]
            if row[2] is None:
                # Complete one recent downward request even if a quiet
                # stop is now below the noise floor. Silence by itself
                # can never create this request. Check HID again first.
                if (core.owned and core.zero_until>=monotonic()
                        and 1<=core.actual<=3 and row[3] in ('weak','disagree','settling')):
                    core.goal=0
                    return True
                if (core.fade_until>=monotonic() and core.actual>=1
                        and row[3] in ('weak','disagree','settling')):
                    core.goal=0
                    return True
                if paused is None: paused=monotonic()
                return False
            paused=None
            return True
        stopcheck=0.
        spk_shown=[None]
        again=0.; missing=False
        def switch(m,now):
            # Small dial crossed into the other half (or first clear reading at start).
            same=m=='headset' and a.detector.mode==m      # first reading, and nothing has moved: keep control
            rose=a.detector.rose(now) and not same
            if m!=a.detector.mode: a.set_mode(m,now)
            route[0]=None
            try: win.set_default(m)
            except Exception as e:
                route[0]=m                                 # not there yet: try again until it is
                if m!='headset' or away[0] is None: log(f'Could not switch Windows output: {e}')
            known[0]=True
            if not same and d is not None:
                level=ask(d); core.reset(level,wheel=level!=core.actual); core.ends=Ends(); checkpoint()
            spk.reset(); spk.seq=a.latest[1] if a.latest is not None else -1
            if rose: (core if m=='headset' else spk).rise0(monotonic())
            a.journal.add(monotonic(),'mode-'+m,core.actual,core.goal)
            log('Headset mode: big dial sets the A50.' if m=='headset' else
                'Speaker mode: big dial sets the speakers.')
        while True:
            now=monotonic()
            if now>=stopcheck:
                if HALT.exists(): break
                if PS5.exists(): return 'ps5'
                if REST is not None and REST(): return 'rest'
                stopcheck=now+.15
                humcheck()
                if route[0] is not None and now>=route[1]:
                    route[1]=now+1.
                    try: win.set_default(route[0]); route[0]=None
                    except Exception: pass
                if soft and a.dual:
                    on=dual and a.detector.mode=='speakers'
                    t=watch.look(list(a.journal.recent),now,(spk.last_set or 0.) if on else core.actual if d is not None else 0)
                    if d is not None or on: STATUS['trouble']=t
                    STATUS['gap']=bool(spk.apart if on else core.apart)
            if a.latest is None or now-a.latest[0]>.35 or now-a.outtime>.35:
                raise RuntimeError('Audio disconnected')
            if cfg and win is None and now>=again:
                again=now+1.                       # are the speakers plugged in yet?
                missing=a.detector.decide(now)=='speakers'      # small dial on Voice, nothing to switch to
                if output_ready(cfg['speakers']['id']):
                    if join() is True:
                        log('Speakers found. Small dial: Game side = headset, Voice side = speakers.')
                        known[0]=False; missing=False; last_shown=None
                    else: again=now+10.
            if dual:
                if not a.alive(): raise RuntimeError('Audio disconnected')
                m=a.detector.decide(now)
                if m is not None and (m!=a.detector.mode or not known[0]):
                    if m!=a.detector.mode or m!='headset': expected=None
                    switch(m,now)
                    last_shown=None
                if a.detector.mode=='speakers':
                    for sample in list(a.journal.recent):
                        if sample[1]>spk.seq: spk.feed(sample)
                    spk.poll(now)
                    if spk.msg!=spk_shown[0] and now-last_log>.12:
                        log(spk.msg); spk_shown[0]=spk.msg; last_log=now
                        STATUS.update(mode='speakers',msg=spk.msg,level=spk.last_set,gap=spk.apart)
                    sleep(.004)
                    continue
                spk_shown[0]=None
            if d is None:
                # No A50. Keep looking for it, and say so only when the dial is turned and nothing can happen.
                p=a.latest[2]
                if p is not None and spot[0] is None: spot[0]=p
                turned=p is not None and abs(p-spot[0])>.7
                if turned and STATUS.get('trouble')!='a50': STATUS['trouble']='a50'
                if last_shown!='gone':
                    last_shown='gone'; STATUS.update(mode='headset',msg='The A50 is not answering.',level=None,gap=False)
                if now>=retry: return 'look'
                sleep(.01)
                continue
            if (a.latest[1]==core.seq or now-a.latest[0]>.070 or now-a.outtime>.17) and now<nextcheck and expected is None:
                sleep(.0015)
                continue
            good=update() if expected is None else False
            if expected is not None and now-last_sent<.007:
                sleep(.001)
                continue
            desire=core.command() if good else None
            if expected is not None or desire is not None or now>=nextcheck:
                t0=monotonic()
                actual=ask(d)
                t1=monotonic()
                a.journal.add(t1,'read',actual,core.goal,(t1-t0)*1000)
                if expected is not None:
                    if actual==expected:
                        core.confirmed=1 if actual>core.actual else -1
                        core.slow=t1-last_sent>.052
                        core.actual=actual
                        core.goal=actual
                    elif actual==core.actual and t1-last_sent<.065:
                        sleep(.003)
                        continue
                    else:
                        core.reset(actual,wheel=True)
                        checkpoint()
                        a.journal.add(t1,'readback-change',actual,actual)
                    expected=None
                elif core.actual!=actual:
                    core.reset(actual,wheel=True)
                    checkpoint()
                    a.journal.add(t1,'external',actual,actual)
                nextcheck=t1+.25
                # Freshness, direction and actual hardware level checked immediately
                # before writing. No upward target survives invalid input.
                good=update()
                desire=core.command() if good else None
                # On a slow acknowledgement check again immediately, using
                # a fresh short query before the next write.
                if desire is not None and t1-t0>=.065:
                    nextcheck=t1
                if (desire is not None and t1-last_sent>=.009 and t1-t0<.065 and
                        not HALT.exists() and a.latest[1]==core.seq):
                    last_sent=monotonic()
                    send(d,[2,12,5,0,8,27,255,desire])
                    core.last_write=last_sent
                    core.zero_until=-1.
                    expected=desire
                    a.journal.add(last_sent,'write',desire,core.goal,(monotonic()-last_sent)*1000)
            if core.mode!=last_event:
                a.journal.add(monotonic(),core.mode,core.actual,core.goal)
                last_event=core.mode
            if now-last_log>.12:
                pct=round(100*core.actual/21)
                if not good:
                    if paused is None or now-paused<.25: continue
                    msg='A50 0% (holding)' if pct==0 else 'No clear reading. Holding at %d%%.'%pct
                    if missing: msg='Speakers not plugged in. Plug them into the PC, or turn the small dial to Game.'
                elif core.apart:
                    msg=f'A50 {pct}%'+(': turn the big dial down to 0 to take over.' if core.mix.stuck else '')
                elif not core.owned:
                    way='up' if core.prev<core.actual else 'down'
                    if abs(core.prev-core.actual)<.8:way='slightly'
                    msg=f'A50 {pct}%: turn the big dial down to 0 to take over.' if ZERO_SYNC else f'Turn {way} to match {pct}% once.'
                else: msg=f'A50 {pct}%'
                if msg!=last_shown:
                    log(msg)
                    STATUS.update(mode=a.detector.mode if dual else 'headset',msg=msg,level=core.actual,gap=core.apart)
                last_log=now
                last_shown=msg
    soft=ZERO_SYNC and getattr(a,'dual',False)
    if not soft:
        with _station() as d: return run(d)
    def gone(e):
        if away[0] is None: away[0]=monotonic(); log(f'The A50 is not answering ({e}). The speakers still work.')
    while True:
        st=d=None
        try:
            st=_station(); d=st.__enter__()
            if away[0] is not None: d.set_nonblocking(1); ask(d)       # really there again?
        except Exception as e:
            if d is None: st=None
            d=None; gone(e)
        try:
            if d is not None and away[0] is not None:
                away[0]=spot[0]=None; STATUS['trouble']=None; known[0]=False; log('The A50 is back.')
            back=run(d)
            if back!='look': return back
        except HeadsetGone as e: gone(e)
        finally:
            if st is not None:
                try: st.__exit__(None,None,None)
                except Exception: pass

# =====================================================================
# Guided dial measurement. Never opens the A50. Never changes any setting.
# =====================================================================
HOURS=('9','10','11','12','1','2','3')
FIRST=(0.,1.,2.,3.,4.,5.,6.)    # hours clockwise from 9 o'clock

def clock(th):
    h=round(th*4)/4
    base=HOURS[int(h)]
    mins=int(round((h-int(h))*60))
    return f'{base}:{mins:02d}' if mins else base+" o'clock"

def pointer_text(th,extra=''):
    label=clock(th); i=int(th); frac=round((th-i)*4)/4
    if th==0: return f"Turn the big dial fully DOWN to its stop (9 o'clock){extra}. Take your hand off, then press Enter. "
    if th==6: return f"Turn the big dial fully UP to its stop (3 o'clock){extra}. Take your hand off, then press Enter. "
    if frac==.5: return f"Line the black pointer up HALFWAY between {HOURS[i]} and {HOURS[i+1]} o'clock ({label}){extra}. Take your hand off, then press Enter. "
    if frac==.25: return f"Line the black pointer up a QUARTER of the way from {HOURS[i]} to {HOURS[i+1]} o'clock ({label}){extra}. Take your hand off, then press Enter. "
    if frac==.75: return f"Line the black pointer up THREE QUARTERS of the way from {HOURS[i]} to {HOURS[i+1]} o'clock ({label}){extra}. Take your hand off, then press Enter. "
    return f"Line the black pointer up with {label}{extra}. Take your hand off, then press Enter. "

def segment(a,t0,t1):
    """Contiguous raw input between t0 and t1 (memory only). Splits at overflow flags."""
    dt=a.n/a.sr
    rows=[r for r in list(a.capture) if r[0]-dt>=t0-1e-9 and r[0]<=t1+1e-9]
    if not rows: return None
    runs=[[rows[0]]]
    for r in rows[1:]:
        if r[2]!=runs[-1][-1][2]: runs.append([r])
        else: runs[-1].append(r)
    best=max(runs,key=len)
    return dict(x=np.concatenate([r[1] for r in best]).astype(np.float64),breaks=len(runs)-1,blocks=len(rows))

def spectra(x,rate):
    """Per-tone levels: live-style 20 ms windows every 10 ms, and one long window."""
    n=round(rate*.010); win=2*n
    freqs=np.asarray(FREQ+BANDS,dtype=float)
    if len(x)<4*win: return None
    w=np.hanning(win); t=np.arange(win)/rate
    k=(2*w/w.sum())*np.exp(-2j*np.pi*freqs[:,None]*t)
    frames=np.lib.stride_tricks.sliding_window_view(x,win,axis=0)[::n]
    live=20*np.log10(np.maximum(np.abs(np.einsum('fw,mcw->mfc',k,frames)),1e-9))
    W=np.hanning(len(x)); T=np.arange(len(x))/rate
    def longwin(fs):
        # The MixAmp (USB clock) and Line In (Realtek clock) drift by tens of ppm: about 1 Hz at
        # 20 kHz, which a 1 s window would see as a level change. Take the best match within +-4 Hz.
        best=None
        for d in np.arange(-4.,4.01,.5):
            kl=(2*W/W.sum())*np.exp(-2j*np.pi*(fs[:,None]+d)*T)
            v=np.abs(kl@x)
            best=v if best is None else np.maximum(best,v)
        return 20*np.log10(np.maximum(best,1e-9))
    long=longwin(freqs)
    vf=np.asarray(VFREQ,dtype=float)
    kv=(2*w/w.sum())*np.exp(-2j*np.pi*vf[:,None]*t)
    vlive=20*np.log10(np.maximum(np.abs(np.einsum('fw,mcw->mfc',kv,frames)),1e-9))
    vlong=longwin(vf)
    return dict(live=live,long=long,peak=float(np.max(np.abs(x))),vlive=vlive,vlong=vlong)

SEQV=(('off',0,.85),('std',1,1.25),('boost',2,1.25),('voice','v',1.25),('std2',1,.85))

def play(a,code):
    """Measurement: one tone set at a time. code 'v' or 'v2' = Voice tones only."""
    if isinstance(code,str): a.hz=0; a.vhz=int(code[1:] or 1)
    else: a.vhz=0; a.hz=code

def visit(a,th,cands,again=False):
    label=clock(th)
    prompt(pointer_text(th,' again' if again else ''),th)
    segs={}
    for key,code,dur in (SEQV if getattr(a,'vtables',None) else SEQ):
        play(a,code)
        t0=monotonic()
        while monotonic()-t0<dur:
            sleep(.05)
            if HALT.exists(): raise KeyboardInterrupt()
            if not a.alive(): raise RuntimeError('Audio stopped during measurement. Check USB and the Line In lead.')
        segs[key]=segment(a,t0+SETTLE,t0+dur)
        if segs[key] is None or len(segs[key]['x'])<a.sr*.3:
            raise RuntimeError('Too little audio captured. Check Line In and USB.')
    a.hz=0; a.vhz=0
    spec={k:spectra(s['x'],a.sr) for k,s in segs.items()}
    v=dict(theta=th,label=label,segs=segs,spec=spec)
    v['breaks']=sum(sg['breaks'] for sg in segs.values())
    # Did the dial move between the first and last standard-pilot parts of this visit?
    v['moved']=0.
    for c in range(spec['std']['long'].shape[1]):
        a1=spec['std']['long'][cands,c]; a2=spec['std2']['long'][cands,c]
        if np.median(a1-spec['off']['long'][cands,c])>=15:
            v['moved']=max(v['moved'],float(abs(np.median(a1-a2))))
    q=[]
    for key,name in (('std','standard'),('boost','stronger')):
        m=max(float(np.median(spec[key]['long'][cands,c]-spec['off']['long'][cands,c])) for c in range(spec[key]['long'].shape[1]))
        q.append(f'{name} {m:.0f} dB above background' if m>=10 else f'{name}: no clear signal')
        v['quick_'+key]=m
    if 'voice' in spec:
        m=max(float(np.median(spec['voice']['vlong'][:,c]-spec['off']['vlong'][:,c])) for c in range(spec['voice']['vlong'].shape[1]))
        q.append(f'voice {m:.0f} dB' if m>=10 else 'voice: no clear signal')
        v['quick_voice']=m
    log(f'  {label}: '+' | '.join(q))
    return v

def detect(prof,x,rate):
    """Run the live Detector unchanged over a captured segment."""
    n=round(rate*.010)
    det=Detector(rate,n,prof)
    att=[];margin=[];status=collections.Counter()
    for b in range(len(x)//n):
        row=det.step(b*.010,x[b*n:(b+1)*n],0)
        if b<3: continue
        status[row[3]]+=1
        att.append(det.att);margin.append(row[6])
    return att,margin,status

def stats(prof,v,keys,ch,rate,hilong,offlong,longkey='long'):
    ids=prof['ids']
    atts=[];margins=[];status=collections.Counter();meds=[]
    for k in keys:
        att,mg,st=detect(prof,v['segs'][k]['x'],rate)
        good=[x for x in att if x is not None]
        if good: meds.append(float(np.median(good)))
        atts+=att;margins+=mg;status.update(st)
    vals=np.asarray([x for x in atts if x is not None])
    L=np.median([v['spec'][k][longkey][ids,ch] for k in keys],axis=0)
    out=dict(valid=len(vals)/max(1,len(atts)),
             att=float(np.median(vals)) if len(vals) else None,
             sd=float(np.std(vals)) if len(vals)>2 else None,
             p10=float(np.percentile(vals,10)) if len(vals) else None,
             p90=float(np.percentile(vals,90)) if len(vals) else None,
             margin=float(np.median(margins)) if margins else -99.,
             peak=max(v['spec'][k]['peak'] for k in keys),
             drift=abs(meds[0]-meds[1]) if len(meds)==2 else 0.,
             breaks=sum(v['segs'][k]['breaks'] for k in keys),
             long_att=float(np.median(np.asarray(hilong)-L)),
             long_margin=float(np.median(L-np.asarray(offlong))),
             status=dict(status))
    out['usable']=bool(out['valid']>=.97 and out['margin']>=17 and out['peak']<.95 and out['breaks']==0)
    # Good enough to be the bottom point (level 0) only: a dropped reading there just holds 0.
    out['bottom_ok']=bool(out['valid']>=.80 and out['margin']>=17 and out['peak']<.95 and out['breaks']==0)
    return out

def knot_levels(sel):
    """Level for each knot angle (ascending). 12 o'clock stays at half (10.5) when it is a
    knot inside the readable range, so the printed centre keeps its meaning; each side is
    linear in angle. Otherwise linear across the whole readable range."""
    lo,hi=sel[0],sel[-1]
    if 3. in sel and lo<3.<hi:
        return [10.5*(t-lo)/(3-lo) if t<=3 else 10.5+10.5*(t-3)/(hi-3) for t in sel]
    return [21*(t-lo)/(hi-lo) for t in sel]

def fit(thetas,M):
    """Choose knots: monotonic, distinct, enough dB per level. Never invents angles.
    Distinct = adjacent readings differ by more than live-reading noise and drift.
    Pointer alignment is checked separately (in degrees) by the 12 o'clock revisit."""
    order=sorted(thetas)
    usable={t:M[t]['usable'] for t in order}
    notes=[]
    def thr(a,b):
        sa=M[a]['sd'] or 0.; sb=M[b]['sd'] or 0.
        return max(.8,2.5*float(np.hypot(sa,sb))+max(M[a]['drift'],M[b]['drift']))
    U=[t for t in order if usable[t]]
    if len(U)<3: return None,'fewer than three positions gave a reliable reading',notes
    top=max(U); i=order.index(top); blk=[top]
    while i>0 and usable[order[i-1]]:
        blk.insert(0,order[i-1]); i-=1
    if len(blk)<len(U): notes.append('ignored isolated readable position(s) below an unreadable one: '+', '.join(clock(t) for t in U if t not in blk))
    if i>0 and M[order[i-1]].get('bottom_ok') and M[order[i-1]]['att'] is not None:
        b=order[i-1]
        if M[b]['att']-M[blk[0]]['att']>=thr(b,blk[0]):
            blk.insert(0,b); notes.append(f'{clock(b)} used as the bottom point ({100*M[b]["valid"]:.0f}% of readings clear)')
    T=blk[-1]; hi=len(blk)-1
    while hi>0 and M[blk[hi-1]]['att']-M[T]['att']<thr(blk[hi-1],T): hi-=1
    B=blk[0]; lo=0
    while lo<hi and M[B]['att']-M[blk[lo+1]]['att']<thr(B,blk[lo+1]): lo+=1
    core=blk[lo:hi+1]
    if hi<len(blk)-1: notes.append(f'no further change above {clock(blk[hi])} (top plateau)')
    if lo>0: notes.append(f'no distinguishable change below {clock(blk[lo])} (bottom flattens)')
    if len(core)<2 or core[-1]-core[0]<2: return None,'readable range shorter than two hours of dial travel',notes
    sel=[core[0]]
    for t in core[1:-1]:
        d=M[sel[-1]]['att']-M[t]['att']
        if d<=-thr(sel[-1],t): return None,f'reading fell between {clock(sel[-1])} and {clock(t)} while turning up (dial moved or setting changed?)',notes
        if d>=thr(sel[-1],t) and M[t]['att']-M[core[-1]]['att']>=thr(t,core[-1]): sel.append(t)
    sel.append(core[-1])
    d=M[sel[-2]]['att']-M[sel[-1]]['att']
    if d<thr(sel[-2],sel[-1]): return None,'end positions not distinguishable',notes
    while True:
        L=knot_levels(sel)
        bad=None
        for j in range(len(sel)-1):
            per=(M[sel[j]]['att']-M[sel[j+1]]['att'])/(L[j+1]-L[j])
            need=max(.4,3*max(M[sel[j]]['sd'] or 0.,M[sel[j+1]]['sd'] or 0.))
            if per<need: bad=j; break
        if bad is None: break
        if len(sel)<=2: return None,'too little change per volume step to avoid flicker',notes
        if bad==0: notes.append(f'{clock(sel[0])} too close to the next point; bottom moved up'); sel.pop(0)
        elif bad==len(sel)-2: notes.append(f'{clock(sel[-1])} too close to the previous point; top moved down'); sel.pop()
        else: sel.pop(bad+1)
        if sel[-1]-sel[0]<2: return None,'readable range shorter than two hours of dial travel',notes
    return sel,None,notes

def evaluate(P,rev,name,keys,cands,ch,rate):
    thetas=sorted(P)
    top=max(thetas)
    F=len(FREQ)
    off=np.concatenate([P[t]['spec']['off']['live'][:,:F,ch] for t in thetas])
    floor=np.percentile(off,95,axis=0)
    offlong=np.max([P[t]['spec']['off']['long'][:F,ch] for t in thetas],axis=0)
    def med(t): return np.median(np.concatenate([P[t]['spec'][k]['live'][:,:F,ch] for k in keys]),axis=0)
    # Reference = loudest unclipped position (normally 3 o'clock, but not assumed).
    clean=[t for t in thetas if max(P[t]['spec'][k]['peak'] for k in keys)<.95]
    if clean: top=max(clean,key=lambda t:(round(float(np.median(med(t)[list(cands)])),1),t))
    hi=med(top)
    hilong=np.median([P[top]['spec'][k]['long'][:F,ch] for k in keys],axis=0)
    res=dict(config=name,channel=ch,ok=False,top_snr={str(FREQ[i]):round(float(hi[i]-floor[i]),1) for i in cands})
    offall=np.concatenate([P[t]['spec']['off']['live'][:,:,ch] for t in thetas])
    hum=float(np.median(offall[:,-1])); bandmed=float(np.median(offall[:,F:-1]))
    res['hum_db']=hum if hum-bandmed>=12 else None
    ids=[i for i in cands if hi[i]-floor[i]>=35]
    if len(ids)>=3:
        rel=[t for t in thetas if np.all(med(t)[ids]-floor[ids]>=18)]
        if rel:
            A=np.asarray([hi[ids]-med(t)[ids] for t in rel])
            dev=np.max(np.abs(A-np.median(A,axis=1,keepdims=True)),axis=0)
            res['tone_spread']={str(FREQ[i]):round(float(d),2) for i,d in zip(ids,dev)}
            ids=[i for i,d in zip(ids,dev) if d<=1.2]
    res['ids']=ids
    if len(ids)<3:
        res['reason']='fewer than three clean, consistent tones'
        return res
    prof=dict(kind='angle',channel=ch,ids=ids,high=hi[ids].tolist(),floor=floor[ids].tolist(),
              span=80.,knot_att=[0.,80.],knot_level=[21.,0.])
    M={t:stats(prof,P[t],keys,ch,rate,hilong[ids],offlong[ids]) for t in thetas}
    rep=None
    if rev is not None and 3. in M:
        r=stats(prof,rev,keys,ch,rate,hilong[ids],offlong[ids])
        res['revisit']=r
        if r['usable'] and M[3.]['usable']: rep=abs(r['att']-M[3.]['att'])
    res['repeat_db']=rep
    res['positions']={str(t):M[t] for t in thetas}
    sel,why,notes=fit(thetas,M)
    res['notes']=notes
    res['prof']=prof
    # Convert the revisit difference to an angle using the local slope around 12 o'clock.
    res['repeat_deg']=None
    if rep is not None and all(t in M and M[t]['usable'] for t in (2.,4.)):
        slope=(M[2.]['att']-M[4.]['att'])/2
        if slope>.5: res['repeat_deg']=30*rep/slope
    if sel is None:
        res['reason']=why
        return res
    if res['repeat_deg'] is not None and res['repeat_deg']>12:
        res['reason']=f"12 o'clock gave different readings on the two visits (about {res['repeat_deg']:.0f} degrees apart). Please measure again, lining the pointer up carefully."
        return res
    lo,hi_t=sel[0],sel[-1]
    res.update(ok=True,knots=sel,theta_lo=lo,theta_hi=hi_t,coverage=(hi_t-lo)/6,
               knot_att=[M[t]['att'] for t in sel],knot_level=knot_levels(sel),
               min_margin=min(M[t]['margin'] for t in sel))
    return res

def evaluate_voice(P,rev,rate,ch,cg_db=0.):
    """Big dial curve as read by the Voice tones (small dial at the centre, Voice at full)."""
    thetas=sorted(t for t in P if 'voice' in P[t]['spec'])
    keys=('voice',)
    res=dict(config='voice',channel=ch,ok=False)
    if len(thetas)<3:
        res['reason']='no Voice measurements'; return res
    off=np.concatenate([P[t]['spec']['off']['vlive'][:,:,ch] for t in thetas])
    floor=np.percentile(off,95,axis=0)
    offlong=np.max([P[t]['spec']['off']['vlong'][:,ch] for t in thetas],axis=0)
    def med(t): return np.median(P[t]['spec']['voice']['vlive'][:,:,ch],axis=0)
    clean=[t for t in thetas if P[t]['spec']['voice']['peak']<.95]
    top=max(clean or thetas,key=lambda t:(round(float(np.median(med(t))),1),t))
    hi=med(top)
    hilong=P[top]['spec']['voice']['vlong'][:,ch]
    res['top_snr']={str(VFREQ[i]):round(float(hi[i]-floor[i]),1) for i in range(len(VFREQ))}
    ids=[i for i in range(len(VFREQ)) if hi[i]-floor[i]>=35]
    if len(ids)>=3:
        rel=[t for t in thetas if np.all(med(t)[ids]-floor[ids]>=18)]
        if rel:
            A=np.asarray([hi[ids]-med(t)[ids] for t in rel])
            dev=np.max(np.abs(A-np.median(A,axis=1,keepdims=True)),axis=0)
            res['tone_spread']={str(VFREQ[i]):round(float(d),2) for i,d in zip(ids,dev)}
            ids=[i for i,d in zip(ids,dev) if d<=1.2]
    res['ids']=ids
    if len(ids)<3:
        res['reason']='fewer than three clean, consistent Voice tones'; return res
    prof=dict(kind='angle',channel=ch,ids=ids,freqs=[VFREQ[i] for i in ids],high=hi[ids].tolist(),
              floor=floor[ids].tolist(),span=80.,knot_att=[0.,80.],knot_level=[21.,0.])
    M={t:stats(prof,P[t],keys,ch,rate,hilong[ids],offlong[ids],'vlong') for t in thetas}
    res['positions']={str(t):M[t] for t in thetas}
    if rev is not None and 'voice' in rev['spec'] and 3. in M:
        r=stats(prof,rev,keys,ch,rate,hilong[ids],offlong[ids],'vlong')
        res['revisit']=r
        if r['usable'] and M[3.]['usable']: res['repeat_db']=abs(r['att']-M[3.]['att'])
    sel,why,notes=fit(thetas,M)
    res['notes']=notes; res['prof']=prof; res['top']=top
    if sel is None:
        res['reason']=why; return res
    res.update(ok=True,knots=sel,theta_lo=sel[0],theta_hi=sel[-1],coverage=(sel[-1]-sel[0])/6,
               knot_att=[M[t]['att'] for t in sel],knot_level=knot_levels(sel),
               min_margin=min(M[t]['margin'] for t in sel))
    return res

def burst(a,code,dur):
    """Play one tone set for dur seconds; return the captured segment (memory only)."""
    play(a,code)
    t0=monotonic()
    while monotonic()-t0<dur:
        sleep(.05)
        if HALT.exists(): raise KeyboardInterrupt()
        if not a.alive(): raise RuntimeError('Audio stopped during measurement. Check USB and the Line In lead.')
    a.hz=0; a.vhz=0
    sg=segment(a,t0+SETTLE,t0+dur)
    if sg is None or len(sg['x'])<a.sr*.3: raise RuntimeError('Too little audio captured. Check Line In and USB.')
    sg['spec']=spectra(sg['x'],a.sr)
    return sg

def tone_level(sg,which,ids,ch):
    sp=sg['spec']
    arr=sp['live'][:,ids,ch] if which=='game' else sp['vlive'][:,ids,ch]
    return float(np.median(arr))

LADDER=(0.,-12.,-24.,-36.)   # extra cuts tried at 3 o'clock when Line In is hot (dB below REF_DB)

def end_refs(a,cands):
    """Small dial at each end, big dial at 3 o'clock: full level and peak of each set.
    Plays each set at a few levels and keeps the loudest that does not overload Line In,
    so a high Line In level is kept and the tones are turned down instead.
    Also checks that each end silences the other set (so the ends were reached)."""
    log('')
    log('Part 1: the small Game/Voice dial. Three short steps.')
    for k,c in enumerate(LADDER):
        a.tables[3+k]=pilot_table(a.rate,a.pilots[2],REF_DB+c); a.vtables[2+k]=pilot_table(a.vrate,a.vpilot,REF_DB+c)
    def ladder(code):
        # Loudest level that stays clear of overload (stop as soon as one does).
        for k,c in enumerate(LADDER):
            sg=burst(a,(3+k) if code=='g' else f'v{2+k}',1.0)
            if sg['spec']['peak']<.9: return k,sg
        return None,sg
    prompt("Big dial to 3 o'clock (full). Small dial fully to GAME. Press Enter ",(6.,'game'))
    seg=dict(off=burst(a,0,.85))
    kg,seg['game']=ladder('g')
    prompt('Small dial fully to VOICE. Press Enter ','voice')
    kv,seg['voice']=ladder('v')
    R=dict(ok=False)
    if kg is None or kv is None:
        R['reason']="Line In overloaded at 3 o'clock even with much quieter tones. Lower the Line In level a little and measure again."
        return R
    # Silence checks at the level just found (other set, this end).
    seg['voice_quiet_game']=burst(a,3+kg,.85)
    prompt('Small dial fully to GAME again. Press Enter ','game')
    seg['game_quiet_voice']=burst(a,f'v{2+kv}',.85)
    cg,cv=REF_DB+LADDER[kg],REF_DB+LADDER[kv]
    if kg or kv: log(f'  Line In is hot: tones turned down {-LADDER[kg]:.0f} dB (Game) and {-LADDER[kv]:.0f} dB (Voice) to fit.')
    chans=seg['off']['x'].shape[1]
    best=None
    vids=list(range(len(VFREQ)))
    for ch in range(chans):
        g=tone_level(seg['game'],'game',cands,ch); g0=tone_level(seg['off'],'game',cands,ch)
        v=tone_level(seg['voice'],'voice',vids,ch); v0=tone_level(seg['off'],'voice',vids,ch)
        gq=tone_level(seg['voice_quiet_game'],'game',cands,ch); vq=tone_level(seg['game_quiet_voice'],'voice',vids,ch)
        r=dict(channel=ch,game=g,voice=v,game_snr=g-g0,voice_snr=v-v0,game_at_voice_end=gq-g,voice_at_game_end=vq-v)
        if best is None or min(r['game_snr'],r['voice_snr'])>min(best['game_snr'],best['voice_snr']): best=r
    R.update(best)
    # Levels and peaks as they would be at the normal pilot level.
    R['game']-=cg; R['voice']-=cv
    R['game_peak']=seg['game']['spec']['peak']*10**(-cg/20); R['voice_peak']=seg['voice']['spec']['peak']*10**(-cv/20)
    R['raw_peaks']=[seg['game']['spec']['peak'],seg['voice']['spec']['peak']]; R['ref_db']=[cg,cv]
    if R['game_snr']<25 or R['voice_snr']<25:
        R['reason']='one tone set was too quiet at 3 o\'clock (lead, Line In level, or the big dial not at full?)'
    elif R['game_at_voice_end']>-10 or R['voice_at_game_end']>-10:
        # At 19-21 kHz each end turns the other set down by about 14-19 dB (Dec 21), not 55-61 dB.
        R['reason']='the small dial did not seem to reach both ends (each end should silence the other set)'
    else: R['ok']=True
    return R

def offsets(a,refs):
    """Loudest levels that fit Line In at 3 o'clock with the other set at its quietest tier."""
    q=10**(TIERS[0]/20)
    pg,pv=refs['game_peak'],refs['voice_peak']
    dg=float(np.max(np.abs(a.tables[2]))); dv=float(np.max(np.abs(a.vtables[1])))
    capg=pg*min(MAX_GAIN/dg,10**((-12-max(a.pilots[2]['amp_db']))/20))   # Line In peak at the digital cap
    capv=pv*MAX_GAIN/dv
    X=Y=HEADROOM/(1+q)
    for _ in range(3):
        X=min(capg,HEADROOM-q*Y); Y=min(capv,HEADROOM-q*X)
    return 20*np.log10(X/pg),20*np.log10(Y/pv),X,Y

def centre(a,cands,refs,go,vo):
    """Small dial to the centre, where both sets are at full. Helps line it up."""
    ch=refs['channel']
    vids=list(range(len(VFREQ)))
    prompt("Small dial to the CENTRE, where both are full. Big dial stays at 3 o'clock. Press Enter ",'centre')
    for attempt in range(4):
        gs=burst(a,2,.85); vs=burst(a,'v',.85)
        dg=refs['game']+go-tone_level(gs,'game',cands,ch)
        dv=refs['voice']+vo-tone_level(vs,'voice',vids,ch)
        if max(dg,dv)<=1.0 or attempt==3:
            if max(dg,dv)>1.0:
                log(f'  Centre: Game {-dg:+.1f} dB, Voice {-dv:+.1f} dB from full. Carrying on; speaker mode may lose a little at the bottom.')
            else: log(f'  Centre is good (Game {-dg:+.1f} dB, Voice {-dv:+.1f} dB from full).')
            return dg,dv
        way='Voice' if dv>dg else 'Game'
        prompt(f'  Game {-dg:+.1f} dB, Voice {-dv:+.1f} dB from full. Turn the small dial a touch towards {way}. Press Enter ','centre')
    return dg,dv

def old_levels(P,old,rate):
    """Where the current auto profile would put each measured position."""
    if not old: return {}
    out={}
    for t in sorted(P):
        ps=[]
        for k in ('std','std2'):
            n=round(rate*.010)
            det=Detector(rate,n,old)
            x=P[t]['segs'][k]['x']
            if x.shape[1]<=old['channel']: return {}
            for b in range(len(x)//n):
                row=det.step(b*.010,x[b*n:(b+1)*n],0)
                if b>=3 and row[2] is not None: ps.append(row[2])
        out[t]=float(np.median(ps)) if len(ps)>=.5*(len(P[t]['segs']['std']['x'])//n) else None
    return out

def analyse(P,rev,rate,cands,old):
    chans=P[min(P)]['segs']['std']['x'].shape[1]
    results=[evaluate(P,rev,name,keys,cands,ch,rate)
             for name,keys in (('standard',('std','std2')),('boost',('boost',))) for ch in range(chans)]
    good=[r for r in results if r['ok']]
    best=max(good,key=lambda r:(round(r['coverage']*12),r['config']=='boost',r['min_margin'])) if good else None
    extras=[]
    if best:
        if best['theta_lo']>0 and best['theta_lo']-.5 not in P: extras.append(best['theta_lo']-.5)
        if best['theta_hi']<6 and best['theta_hi']-.5 not in P: extras.append(best['theta_hi']-.5)
    return dict(results=results,best=best,old=old_levels(P,old,rate),extras=extras)

def lvl(th,best):
    if not best: return None
    return float(np.interp(th,best['knots'],best['knot_level']))

def old_range(oldmap):
    """Measured points: highest one still at 0 or unreadable (from the bottom), lowest at full."""
    ts=sorted(oldmap)
    z=f=None
    for t in ts:
        if oldmap[t] is None or oldmap[t]<=.5: z=t
        else: break
    for t in reversed(ts):
        if oldmap[t] is not None and oldmap[t]>=20.5: f=t
        else: break
    return z,f

def report(R,P):
    best=R['best']
    log('')
    log('Position     Standard pilot          Stronger pilot          New    Old')
    log('             atten  +/-  margin ok   atten  +/-  margin ok   level  level')
    def cell(r):
        if r is None: return ' '*24
        a='  -  ' if r['att'] is None else f"{r['att']:5.1f}"
        s='  - ' if r['sd'] is None else f"{r['sd']:4.1f}"
        return f"{a} {s} {r['margin']:6.1f} {100*r['valid']:3.0f}%"
    pick={}
    for name in ('standard','boost'):
        ch=best['channel'] if best else 0
        pick[name]=next((r for r in R['results'] if r['config']==name and r['channel']==ch),None)
    for t in sorted(P):
        row=[(pick[n]['positions'].get(str(t)) if pick[n] and 'positions' in pick[n] else None) for n in ('standard','boost')]
        new=lvl(t,best); old=R['old'].get(t)
        ns='  -  ' if new is None else f'{new:5.1f}'
        os_='  -  ' if old is None else f'{old:5.1f}'
        log(f'{P[t]["label"]:<12} {cell(row[0])}  {cell(row[1])}  {ns}  {os_}')
    quiet=[]
    for t in sorted(P):
        for n,tag in (('standard','standard'),('boost','stronger')):
            r=pick[n]['positions'].get(str(t)) if pick[n] and 'positions' in pick[n] else None
            if r and not r['usable']:
                quiet.append(f"{P[t]['label']} {tag} {r['long_margin']:.0f} dB")
    if quiet: log('Long 1 s average for unreadable points (above background): '+'; '.join(quiet))
    for r in R['results']:
        tag=f"{'standard' if r['config']=='standard' else 'stronger'} pilot, input {r['channel']+1}"
        if r['ok']: log(f"  {tag}: usable {clock(r['theta_lo'])} to {clock(r['theta_hi'])} ({100*r['coverage']:.0f}% of the printed arc)")
        else: log(f"  {tag}: not usable ({r.get('reason','?')})")
        for n in r.get('notes',[]): log(f'      note: {n}')
    V=R.get('voice')
    if V:
        if V['ok']: log(f"  Voice tones (speaker mode): usable {clock(V['theta_lo'])} to {clock(V['theta_hi'])} ({100*V['coverage']:.0f}% of the printed arc)")
        else: log(f"  Voice tones (speaker mode): not usable ({V.get('reason','?')})")
        for n in V.get('notes',[]): log(f'      note: {n}')
    if R['old']:
        z,f=old_range(R['old'])
        zs=f'0 or unreadable up to {clock(z)}' if z is not None else 'above 0 at every measured point'
        fs=f'full volume from {clock(f)}' if f is not None else 'below full at every measured point'
        log(f'  Current profile on these readings: {zs}; {fs}.')
    if best:
        rep=best.get('repeat_db'); deg=best.get('repeat_deg')
        if rep is not None:
            ang=f', about {deg:.0f} degrees of pointer' if deg is not None else ''
            log(f"  12 o'clock revisit differed by {rep:.2f} dB{ang}.")

def save_results(R,P,a,stamp):
    def clean(x):
        if isinstance(x,dict): return {str(k):clean(v) for k,v in x.items() if k not in ('prof',)}
        if isinstance(x,(list,tuple)): return [clean(v) for v in x]
        if isinstance(x,(np.floating,float)): return None if not np.isfinite(x) else round(float(x),3)
        if isinstance(x,np.integer): return int(x)
        if isinstance(x,np.ndarray): return clean(x.tolist())
        return x
    detail={}
    for t,v in sorted(P.items()):
        d={}
        for k,s in v['spec'].items():
            if s is None: continue
            d[k]=dict(tone_db_median=np.median(s['live'][:,:len(FREQ),:],axis=0).T,
                      tone_db_p10=np.percentile(s['live'][:,:len(FREQ),:],10,axis=0).T,
                      tone_db_p90=np.percentile(s['live'][:,:len(FREQ),:],90,axis=0).T,
                      tone_db_p95=np.percentile(s['live'][:,:len(FREQ),:],95,axis=0).T,
                      tone_db_long=s['long'][:len(FREQ),:].T,
                      band_db_median=np.median(np.median(s['live'][:,len(FREQ):-1,:],axis=1),axis=0),
                      hum_1000_long=s['long'][-1,:],peak=s['peak'],
                      windows=s['live'].shape[0],breaks=v['segs'][k]['breaks'])
            if 'vlive' in s: d[k]['voice_db_median']=np.median(s['vlive'],axis=0).T
        detail[v['label']]=dict(theta=t,**d)
    out=dict(created=time.strftime('%F %T'),devices=a.profile,tones=list(FREQ),
             pilots={'standard':a.pilots[1],'stronger':a.pilots[2]},
             best=R['best'],results=R['results'],old_levels={clock(t):v for t,v in R['old'].items()},
             voice=R.get('voice'),dual={k:v for k,v in (R.get('dual') or {}).items()},voice_tones=list(VFREQ),
             positions=detail,note='Numbers only. No audio is saved.')
    out=clean(out)
    name=f'MixAmp-Measure-{stamp}'
    for folder in (Path(__file__).resolve().parent,ROOT):
        try:
            (folder/(name+'.json')).write_text(json.dumps(out,indent=1))
            import csv
            with (folder/(name+'.csv')).open('w',newline='',encoding='utf-8') as f:
                w=csv.writer(f)
                w.writerow(['position','theta_h','pilot','input','usable','valid','atten_db','atten_sd','margin_db','long_atten_db','long_margin_db','peak','drift_db','new_level','old_level'])
                for r in R['results']:
                    for t,s in (r.get('positions') or {}).items():
                        th=float(t)
                        w.writerow([clock(th),th,r['config'],r['channel']+1,s['usable'],round(s['valid'],3),
                                    s['att'] and round(s['att'],2),s['sd'] and round(s['sd'],2),round(s['margin'],1),
                                    round(s['long_att'],2),round(s['long_margin'],1),round(s['peak'],4),round(s['drift'],2),
                                    lvl(th,R['best']) if r is R['best'] else '',R['old'].get(th,'')])
            return folder/(name+'.json')
        except OSError: continue
    return None

def dual_block(R,P,a,D,cands):
    """Headset/speaker data for the profile, or (None, reason)."""
    if not D.get('on'): return None,'not measured'
    V=R.get('voice')
    if not V or not V['ok']: return None,(V or {}).get('reason','Voice tones not readable')
    ch=D['ch']
    boost=[r for r in R['results'] if r['config']=='boost' and r['channel']==ch and r['ok']]
    if not boost: return None,'the stronger Game pilot was not usable on the same input'
    best=boost[0]
    if 6. not in P: return None,"no 3 o'clock reading"
    refs=D['refs']
    sp=P[6.]['spec']
    cg=refs['game']+D['go']-float(np.median(sp['boost']['live'][:,cands,ch]))
    cv=refs['voice']+D['vo']-float(np.median(sp['voice']['vlive'][:,:,ch]))
    if min(cg,cv)<-1.5: return None,"3 o'clock read louder at the centre than at the ends (dial moved?)"
    cg=max(cg,0.); cv=max(cv,0.)
    # Line In peaks at the loudest point of the big dial, with each set at full.
    pg=max(P[t]['spec'][k]['peak'] for t in P for k in ('boost',))*10**(cg/20)
    pv=max(P[t]['spec']['voice']['peak'] for t in P if 'voice' in P[t]['spec'])*10**(cv/20)
    q=10**(TIERS[0]/20); X=Y=HEADROOM/(1+q)
    for _ in range(3):
        X=min(pg,HEADROOM-q*Y); Y=min(pv,HEADROOM-q*X)
    go=float(20*np.log10(X/pg)); vo=float(20*np.log10(Y/pv))
    order=np.argsort(V['knot_att'])
    lev=[round(float(V['knot_level'][i]),3) for i in order]; lev[0]=21.; lev[-1]=0.
    voice=dict(channel=ch,ids=V['ids'],freqs=V['prof']['freqs'],
               high=[round(h+cv,3) for h in V['prof']['high']],floor=[round(f,3) for f in V['prof']['floor']],
               knot_att=[round(float(V['knot_att'][i]),3) for i in order],knot_level=lev,
               knot_theta=[float(V['knots'][i]) for i in order],theta_lo=V['theta_lo'],theta_hi=V['theta_hi'],
               pilot=a.vpilot,rate=a.vrate)
    out=dict(voice=voice,game_peak=round(X,4),voice_peak=round(Y,4),game_offset_db=round(go,2),voice_offset_db=round(vo,2),
             centre_db=[round(cg,2),round(cv,2)],_best=best,_cg=cg)
    return out,None

def make_profile(R,a):
    b=R['best']
    pilot=a.pilots[1] if b['config']=='standard' else a.pilots[2]
    order=np.argsort(b['knot_att'])
    prof=dict(version=1,kind='angle',created=time.strftime('%Y-%m-%d %H:%M'),profile=a.profile,tones=list(FREQ),
              pilot=pilot,channel=b['channel'],ids=b['ids'],high=b['prof']['high'],floor=b['prof']['floor'],
              knot_att=[round(float(b['knot_att'][i]),3) for i in order],
              knot_level=[round(float(b['knot_level'][i]),3) for i in order],
              knot_theta=[float(b['knots'][i]) for i in order],
              theta_lo=b['theta_lo'],theta_hi=b['theta_hi'],coverage=round(b['coverage'],3),
              hum_db=None if b.get('hum_db') is None else round(b['hum_db'],2),mapping='centre',
              line_in_level=line_in_level())
    prof['knot_level'][0]=21.;prof['knot_level'][-1]=0.
    prof['span']=float(max(prof['knot_att']))
    if not valid_angle(prof): raise RuntimeError('Internal check failed on the new profile. Nothing saved.')
    return prof

def measure(a,old):
    cands=list(old['ids']) if old else list(DEFAULT_IDS)
    log('Dial measurement. The headset volume is NOT touched. Nothing is changed in Windows.')
    log('Keep the MixAmp headphone jack connected only to Line In. Leave EQ and Dolby as they are.')
    a.open(None,measure=cands,voice=True)
    stamp=time.strftime('%Y%m%d-%H%M%S')
    a.hz=0; a.vhz=0
    sleep(.8)
    if not a.alive(): raise RuntimeError('No audio from Line In. Check the pink jack and Realtek settings.')
    P={};rev=None;R=None
    D=dict(on=False)        # headset/speaker data
    if a.vtables:
        refs=end_refs(a,cands)
        D['refs']=refs
        if refs['ok']:
            go,vo,X,Y=offsets(a,refs)
            # From here on, play both sets at the levels live control will use.
            a.pilots[2]=dict(a.pilots[2],amp_db=[x+go for x in a.pilots[2]['amp_db']])
            a.tables[2]=pilot_table(a.rate,a.pilots[2])
            a.vpilot=dict(a.vpilot,amp_db=[x+vo for x in a.vpilot['amp_db']])
            a.vtables[1]=pilot_table(a.vrate,a.vpilot)
            D.update(on=True,go=go,vo=vo,X=X,Y=Y,ch=refs['channel'])
            D['centre']=centre(a,cands,refs,go,vo)
            log('')
            log('Part 2: the big dial. Leave the small dial at the centre from now on.')
        else:
            log(f"Speaker mode skipped: {refs['reason']}.")
            a.vtables={}
            prompt('Small dial fully to GAME for the rest. Press Enter ','game')
    else:
        log('MixAmp Voice output not found. Measuring the headset only.')
    log(f"Stronger pilot: {len(cands)} tones at {a.pilots[2]['amp_db'][0]:.1f} dBFS each (standard is -34).")
    try:
        def steady(th,again=False):
            v=visit(a,th,cands,again)
            if v['moved']>1.5:
                log(f"  The reading changed while measuring {v['label']} (dial moved?). Once more, please.")
                v=visit(a,th,cands,True)
            elif v['breaks']:
                log(f"  Audio glitch while measuring {v['label']}. Once more, please.")
                v=visit(a,th,cands,True)
            return v
        for th in FIRST:
            v=steady(th)
            P[th]=v
            if th>=3 and max(v['quick_std'],v['quick_boost'])<10 and all(max(P[t]['quick_std'],P[t]['quick_boost'])<10 for t in P if t>=3):
                raise RuntimeError(f"No pilot at {v['label']} with either level. Check the lead is in the MixAmp headphone jack and the PC pink jack.")
        rev=steady(3.,True)
        R=analyse(P,rev,a.sr,cands,old)
        if R['extras']:
            log('Two more short positions will pin down where the usable range ends.' if len(R['extras'])>1 else 'One more short position will pin down where the usable range ends.')
            for th in R['extras']:
                P[th]=steady(th)
            R=analyse(P,rev,a.sr,cands,old)
        # Quarter-hour step at the bottom when the half-hour below the range is unreadable.
        b=R['best']
        if b and b['theta_lo']>0 and b['theta_lo']-.25 not in P and b['theta_lo']-.5 in P:
            log('One more position at the bottom, a quarter-hour step.')
            P[b['theta_lo']-.25]=steady(b['theta_lo']-.25)
            R=analyse(P,rev,a.sr,cands,old)
        if D['on']:
            V=evaluate_voice(P,rev,a.sr,D['ch'])
            R['voice']=V
            # Voice-only bottom search: at most two more positions, half then quarter hour below its range.
            for _ in range(2):
                if not V['ok'] or V['theta_lo']<=0: break
                below=[t for t in P if t<V['theta_lo']]
                gap=V['theta_lo']-max(below) if below else 9.
                if gap<=.26: break
                th=V['theta_lo']-(.5 if gap>.5 else .25)
                log('One more position for speaker mode.')
                P[th]=steady(th)
                R=analyse(P,rev,a.sr,cands,old); V=evaluate_voice(P,rev,a.sr,D['ch']); R['voice']=V
    finally:
        a.hz=0; a.vhz=0
        if P:
            if R is None:
                try: R=analyse(P,rev,a.sr,cands,old) if len(P)>=3 else dict(results=[],best=None,old={},extras=[])
                except Exception as e: log(f'Analysis failed: {e}'); R=dict(results=[],best=None,old={},extras=[])
            R['dual']={k:v for k,v in D.items()}
            path=save_results(R,P,a,stamp)
            if path: log(f'Numbers saved (no audio): {path}')
    report(R,P)
    best=R['best']
    if not best:
        log('No measured profile saved. Your current set-up is unchanged.')
        return None
    dual,why=dual_block(R,P,a,D,cands)
    if D['on'] and dual is None: log(f'Speaker mode not saved: {why}')
    if dual: R['best']=best=dual.pop('_best')
    prof=make_profile(R,a)
    if dual:
        cg=dual.pop('_cg')
        prof['high']=[round(h+cg,3) for h in prof['high']]
        prof['dual']=dual
        if not valid_dual(prof):
            log('Speaker mode data failed its own check. Saved for the headset only.'); prof.pop('dual')
    if ANGLE.exists():
        shutil.copy2(ANGLE,ROOT/'angle-profile.previous.json')
    tmp=ANGLE.with_suffix('.tmp')
    tmp.write_text(json.dumps(prof,indent=1,allow_nan=False))
    tmp.replace(ANGLE)
    pilot='standard' if best['config']=='standard' else 'stronger'
    log(f"Saved measured profile: {pilot} pilot, input {best['channel']+1}, "
        f"0 at {clock(best['theta_lo'])}, full at {clock(best['theta_hi'])}, centre (12 o'clock) = {lvl(3.,best):.1f}.")
    lost=[]
    if best['theta_lo']>0: lost.append(f"9 o'clock to {clock(best['theta_lo'])} stays at 0 (too quiet to read)")
    if best['theta_hi']<6: lost.append(f"{clock(best['theta_hi'])} to 3 o'clock stays at full (no further change)")
    if lost: log('Dial travel that cannot be used: '+'; '.join(lost)+'.')
    if prof.get('dual'):
        v=prof['dual']['voice']
        vc=float(np.interp(3.,sorted(v['knot_theta']),[l for _,l in sorted(zip(v['knot_theta'],v['knot_level']))]))
        log(f"Speaker mode: 0 at {clock(v['theta_lo'])}, {vc:.1f} at 12 o'clock, full at {clock(v['theta_hi'])}.")
        if not MODES.exists(): log('Next, once: run with --devices to pick the headset and speaker outputs.')
    log('Now turn the big dial to a comfortable level. Then start live control with:')
    log(f'  py "{Path(__file__).resolve()}"')
    log('To go back to your previous behaviour: add --rollback')
    return prof

# =====================================================================
# Quick re-measure after a level change (for example the small Game/Voice dial).
# The big dial's curve keeps its shape; only the overall level moves. So it
# measures 3 o'clock, 12 o'clock (shape check) and the bottom, and keeps the
# rest of the measured curve. Never opens the A50.
# =====================================================================
QSEQ=(('off',0,.85),('p',1,1.25),('p2',1,.85))

def qvisit(a,th,ids,ch):
    prompt(pointer_text(th),th)
    for attempt in (0,1):
        segs={}
        for key,code,dur in QSEQ:
            a.hz=code
            t0=monotonic()
            while monotonic()-t0<dur:
                sleep(.05)
                if HALT.exists(): raise KeyboardInterrupt()
                if not a.alive(): raise RuntimeError('Audio stopped during measurement. Check USB and the Line In lead.')
            segs[key]=segment(a,t0+SETTLE,t0+dur)
            if segs[key] is None or len(segs[key]['x'])<a.sr*.3:
                raise RuntimeError('Too little audio captured. Check Line In and USB.')
        a.hz=0
        spec={k:spectra(sg['x'],a.sr) for k,sg in segs.items()}
        off=spec['off']['long'][ids,ch]
        m=float(np.median(spec['p']['long'][ids,ch]-off))
        moved=abs(float(np.median(spec['p']['long'][ids,ch]-spec['p2']['long'][ids,ch]))) if m>=15 else 0.
        breaks=sum(sg['breaks'] for sg in segs.values())
        if (moved>1.5 or breaks) and attempt==0:
            log(f"  {'The reading changed' if moved>1.5 else 'Audio glitch'} while measuring {clock(th)}. Once more, please.")
            prompt(pointer_text(th,' again'),th)
            continue
        log(f"  {clock(th)}: {m:.0f} dB above background" if m>=10 else f"  {clock(th)}: no clear signal")
        return dict(theta=th,label=clock(th),segs=segs,spec=spec)

def quick(a):
    prof=load_angle()
    if not prof: raise RuntimeError('No measured profile yet. Run --measure once first.')
    ids=list(prof['ids']); ch=prof['channel']; F=len(FREQ)
    log('Quick re-measure. The headset volume is NOT touched. Nothing is changed in Windows.')
    log('Leave the small Game/Voice dial where you want to keep it from now on.')
    a.open(None,measure=ids)
    a.pilots[1]=prof['pilot']; a.tables[1]=pilot_table(a.rate,prof['pilot'])
    if not same_devices(a.profile,prof['profile']): raise RuntimeError('Audio devices or format changed. Run the full --measure.')
    a.hz=0; sleep(.8)
    if not a.alive(): raise RuntimeError('No audio from Line In. Check the pink jack and Realtek settings.')
    P={}
    for th in (6.,3.,1.5,1.):
        P[th]=qvisit(a,th,ids,ch)
    def measure_all():
        thetas=sorted(P)
        off=np.concatenate([P[t]['spec']['off']['live'][:,:F,ch] for t in thetas])
        floor=np.percentile(off,95,axis=0)
        offlong=np.max([P[t]['spec']['off']['long'][:F,ch] for t in thetas],axis=0)
        hi=np.median(np.concatenate([P[6.]['spec'][k]['live'][:,:F,ch] for k in ('p','p2')]),axis=0)
        hilong=np.median([P[6.]['spec'][k]['long'][:F,ch] for k in ('p','p2')],axis=0)
        tmp=dict(kind='angle',channel=ch,ids=ids,high=hi[ids].tolist(),floor=floor[ids].tolist(),
                 span=80.,knot_att=[0.,80.],knot_level=[21.,0.])
        M={t:stats(tmp,P[t],('p','p2'),ch,a.sr,hilong[ids],offlong[ids]) for t in thetas}
        return tmp,M,offlong
    tmp,M,_=measure_all()
    # Up to two more bottom positions, only where they can extend the range.
    for _ in range(2):
        lowest=min(t for t in P)
        if M[lowest]['usable'] and lowest>0: nxt=max(0.,lowest-.5) if lowest>=.5 else 0.
        elif not M[lowest]['usable']:
            above=min(t for t in P if t>lowest)
            nxt=(lowest+above)/2 if M[above]['usable'] and above-lowest>.25 else None
        else: nxt=None
        if nxt is None or nxt in P: break
        P[nxt]=qvisit(a,nxt,ids,ch)
        tmp,M,_=measure_all()
    a.hz=0
    shift=float(np.mean(np.asarray(tmp['high'])-np.asarray(prof['high'])))
    old=dict(sorted(zip(prof['knot_theta'],prof['knot_att'])))
    log('')
    log(f'Pilot level at 3 o\'clock changed by {shift:+.1f} dB since the last measurement.')
    if not M[6.]['usable'] or not M[3.]['usable']:
        raise RuntimeError('3 o\'clock or 12 o\'clock did not read cleanly. Profile unchanged. Run the full --measure.')
    oldmid=float(np.interp(3.,list(old),list(old.values())))
    diff=M[3.]['att']-oldmid
    log(f'Shape check at 12 o\'clock: {M[3.]["att"]:.1f} dB below full now, {oldmid:.1f} dB before ({diff:+.1f}).')
    if abs(diff)>2.:
        raise RuntimeError('The dial curve looks different from last time. Profile unchanged. Run the full --measure.')
    # Combine: new readings where measured, earlier knots elsewhere.
    C={}
    for t,att in old.items():
        if t not in P: C[t]=dict(usable=True,att=float(att),sd=.1,drift=0.,margin=99.)
    for t in P: C[t]=M[t]
    thetas=sorted(C)
    sel,why,notes=fit(thetas,C)
    log('Position     atten  +/-  margin ok')
    for t in sorted(P):
        r=M[t]
        at='  -  ' if r['att'] is None else f"{r['att']:5.1f}"
        sd='  - ' if r['sd'] is None else f"{r['sd']:4.1f}"
        log(f"{clock(t):<12} {at} {sd} {r['margin']:6.1f} {100*r['valid']:3.0f}%")
    for n in notes: log('  note: '+n)
    if sel is None: raise RuntimeError(f'No usable mapping ({why}). Profile unchanged.')
    L=knot_levels(sel)
    order=sorted(range(len(sel)),key=lambda j:C[sel[j]]['att'])
    new=dict(prof)
    new.update(created=time.strftime('%Y-%m-%d %H:%M'),high=tmp['high'],floor=tmp['floor'],
               knot_att=[round(float(C[sel[j]]['att']),3) for j in order],
               knot_level=[round(float(L[j]),3) for j in order],knot_theta=[float(sel[j]) for j in order],
               theta_lo=sel[0],theta_hi=sel[-1],coverage=round((sel[-1]-sel[0])/6,3),mapping='centre',
               span=float(max(C[t]['att'] for t in sel)),quick_shift_db=round(shift,2))
    new['knot_level'][0]=21.;new['knot_level'][-1]=0.
    if new.pop('dual',None) is not None:
        log('Speaker mode is off after a quick re-measure. Run the full --measure to bring it back.')
    if not valid_angle(new): raise RuntimeError('Internal check failed on the new profile. Nothing saved.')
    shutil.copy2(ANGLE,ROOT/'angle-profile.previous.json')
    tmpf=ANGLE.with_suffix('.tmp'); tmpf.write_text(json.dumps(new,indent=1,allow_nan=False)); tmpf.replace(ANGLE)
    try:
        out=dict(created=time.strftime('%F %T'),shift_db=shift,positions={clock(t):M[t] for t in sorted(P)},
                 old_theta_lo=prof['theta_lo'],new_theta_lo=sel[0])
        (Path(__file__).resolve().parent/('MixAmp-Quick-'+time.strftime('%Y%m%d-%H%M%S')+'.json')).write_text(json.dumps(out,indent=1,default=float))
    except OSError: pass
    was,now=prof['theta_lo'],sel[0]
    better=f' (was {clock(was)})' if now<was else (' (same as before)' if now==was else f' (was {clock(was)})')
    log(f"Saved. 0 at {clock(now)}{better}, half at 12 o'clock, full at {clock(sel[-1])}.")
    log('Previous profile kept as angle-profile.previous.json.')
    log('Now turn the big dial to a comfortable level, then start live control as usual.')
    return new

def load_auto():
    if not CAL.exists(): raise RuntimeError('Run --calibrate first.')
    cal=json.loads(CAL.read_text())
    if not (cal['tones']==list(FREQ) and 0<=cal['channel']<cal['profile'][4] and
            15<=cal['span']<=130 and len(cal['ids'])==len(cal['high'])==len(cal['floor']) and
            len(set(cal['ids']))>=2 and set(cal['ids'])<=set(range(len(FREQ)))):
        raise RuntimeError('Profile invalid. Run --calibrate.')
    return cal

def valid_angle(cal):
    try:
        k=np.asarray(cal['knot_att'],float); v=np.asarray(cal['knot_level'],float)
        p=cal['pilot']
        return (cal.get('kind')=='angle' and cal['tones']==list(FREQ) and
                0<=cal['channel']<cal['profile'][4] and len(cal['ids'])>=3 and
                len(set(cal['ids']))==len(cal['ids']) and set(cal['ids'])<=set(p['ids'])<=set(range(len(FREQ))) and
                len(cal['ids'])==len(cal['high'])==len(cal['floor']) and
                len(p['ids'])==len(p['amp_db'])==len(p['phases']) and all(-70<=x<=-12 for x in p['amp_db']) and
                len(k)==len(v)>=2 and np.all(np.diff(k)>0) and np.all(np.diff(v)<0) and
                abs(v[0]-21)<1e-6 and abs(v[-1])<1e-6 and 5<=cal['span']<=130 and np.all(np.isfinite(cal['high'])))
    except (KeyError,TypeError,ValueError):
        return False

def valid_dual(cal):
    try:
        d=cal['dual']; v=d['voice']
        k=np.asarray(v['knot_att'],float); L=np.asarray(v['knot_level'],float)
        return (len(v['freqs'])==len(v['ids'])>=3 and set(v['freqs'])<=set(VFREQ) and len(v['high'])==len(v['floor'])==len(v['ids']) and
                all(-70<=x<=-6 for x in v['pilot']['amp_db']) and list(v['pilot']['freqs'])==list(VFREQ) and
                d['game_peak']+10**(TIERS[0]/20)*d['voice_peak']<=HEADROOM+.01 and
                d['voice_peak']+10**(TIERS[0]/20)*d['game_peak']<=HEADROOM+.01 and
                len(k)==len(L)>=2 and np.all(np.diff(k)>0) and np.all(np.diff(L)<0) and abs(L[0]-21)<1e-6 and abs(L[-1])<1e-6 and
                0<d['game_peak']<=HEADROOM+1e-6 and 0<d['voice_peak']<=HEADROOM+1e-6 and
                -30<=d['game_offset_db']<=12 and -30<=d['voice_offset_db']<=12 and np.all(np.isfinite(v['high'])) and
                0<=v['channel']<cal['profile'][4] and int(v['rate'])>0)
    except (KeyError,TypeError,ValueError):
        return False

def upgrade(cal):
    """Profiles saved before the centre rule: recompute levels from the stored knot angles.
    Measured attenuations are unchanged. Keeps the old levels if any step would get too fine."""
    if cal.get('mapping')=='centre': return cal,False
    pairs=sorted(zip(cal['knot_theta'],cal['knot_att']))
    sel=[t for t,_ in pairs]; att=[a for _,a in pairs]
    L=knot_levels(sel)
    for j in range(len(sel)-1):
        if L[j+1]-L[j]>0 and (att[j]-att[j+1])/(L[j+1]-L[j])<.4: return cal,False
    new=dict(cal)
    order=sorted(range(len(sel)),key=lambda j:att[j])
    new['knot_att']=[att[j] for j in order]
    new['knot_level']=[round(L[j],3) for j in order]
    new['knot_level'][0]=21.;new['knot_level'][-1]=0.
    new['knot_theta']=[sel[j] for j in order]
    new['mapping']='centre'
    return (new,True) if valid_angle(new) else (cal,False)

def load_angle():
    if not ANGLE.exists(): return None
    cal=json.loads(ANGLE.read_text())
    if cal.get('tones') and list(cal['tones'])!=list(FREQ):
        raise RuntimeError('The test tones have moved above hearing in this version. Measure the dials once (about 3 minutes).')
    if not valid_angle(cal):
        raise RuntimeError('Measured profile invalid. Run --rollback, or --measure again.')
    if cal.get('dual') and not valid_dual(cal):
        log('Headset/speaker data in the profile is invalid. Headset only until --measure is run again.')
        cal.pop('dual',None)
    cal,changed=upgrade(cal)
    if changed:
        try:
            shutil.copy2(ANGLE,ROOT/'angle-profile.even-spread.json')
            tmp=ANGLE.with_suffix('.tmp'); tmp.write_text(json.dumps(cal,indent=1,allow_nan=False)); tmp.replace(ANGLE)
            log('Profile updated: 12 o\'clock now stays at half volume (old version kept as angle-profile.even-spread.json).')
        except OSError: pass
    return cal

def load():
    cal=load_angle()
    if cal:
        th=sorted(zip(cal['knot_theta'],cal['knot_level']))
        centre=float(np.interp(3.,[t for t,_ in th],[v for _,v in th]))
        log(f"Using the measured dial profile from {cal.get('created','?')}: 0 at {clock(th[0][0])}, "
            f"{centre:.1f} at 12 o'clock, full at {clock(th[-1][0])}. To go back: --rollback")
        return cal
    return load_auto()

def install(remove):
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER,RUN) as key:
        if remove:
            HALT.touch()
            try: winreg.DeleteValue(key,NAME)
            except FileNotFoundError: pass
            log('MixAmp background stop requested and sign-in entry removed. USB dial left alone.')
            return
        load()
        exe=Path(sys.executable).with_name('pythonw.exe')
        if not exe.is_file(): raise RuntimeError('pythonw.exe unavailable.')
        args=[str(exe),str(APP),'--background']
        cmd=subprocess.list2cmdline(args)
        if len(cmd)>259: raise RuntimeError('Startup path too long.')
        if Path(__file__).resolve()!=APP.resolve(): shutil.copy2(__file__,APP)
        winreg.SetValueEx(key,NAME,0,winreg.REG_SZ,cmd)
        if winreg.QueryValueEx(key,NAME)[0]!=cmd: raise RuntimeError('Startup verification failed')
    log('Sign-in entry saved. Starting hidden controller. Status log: '+str(ROOT/'status.log'))
    return args

def rollback():
    if not ANGLE.exists():
        log('No measured profile is active. Live control already uses auto-profile.json.')
        return
    off=ROOT/'angle-profile.disabled.json'
    ANGLE.replace(off)
    log(f'Measured profile switched off (kept as {off.name}). Live control now uses auto-profile.json.')
    log('To use it again, rename it back to angle-profile.json, or run --measure.')

def main():
    parser=argparse.ArgumentParser()
    opts=parser.add_mutually_exclusive_group()
    for arg in ('calibrate','install','remove','background','measure','rollback','quick','devices'):
        opts.add_argument('--'+arg,action='store_true')
    args=parser.parse_args()
    ROOT.mkdir(parents=True,exist_ok=True)
    if args.remove:
        install(True)
        return
    if args.rollback:
        rollback()
        return
    if args.devices:
        setup_devices()
        return
    k=ctypes.WinDLL('kernel32',use_last_error=True)
    k.CreateMutexW.restype=ctypes.c_void_p
    k.CreateMutexW.argtypes=[ctypes.c_void_p,ctypes.c_int,ctypes.c_wchar_p]
    k.CloseHandle.argtypes=[ctypes.c_void_p]
    mutex=k.CreateMutexW(None,0,r'Local\MixAmpKnobController')
    if not mutex: raise ctypes.WinError(ctypes.get_last_error())
    if ctypes.get_last_error()==183: raise RuntimeError('MixAmp controller already active. Stop the previous MixAmp script first.')
    launch=None
    journal=Journal()
    try:
        if args.background and HALT.exists(): return
        HALT.unlink(missing_ok=True)
        deps(args.background)
        if args.install:
            launch=install(False)
        elif args.measure:
            try: old=load_auto()
            except Exception: old=None
            a=Audio(journal)
            try: measure(a,old)
            finally: a.close()
        elif args.quick:
            a=Audio(journal)
            try: quick(a)
            finally: a.close()
        else:
            cal=None if args.calibrate else load()
            dual=bool(cal and cal.get('dual') and MODES.exists())
            if cal and cal.get('dual') and not MODES.exists():
                log('Headset only. To use the small dial for the speakers, run --devices once.')
            if dual:
                from importlib.util import find_spec
                if not (find_spec('pycaw') and find_spec('comtypes')):
                    log('Headset only: pycaw is missing. Run --devices once to install it.'); dual=False
            while not HALT.exists():
                if PS5.exists():
                    ps5_wait(lambda:HALT.exists(),STATUS)
                    continue
                a=Audio(journal)
                try:
                    a.open(cal,dual=dual)
                    if cal is None:
                        cal=scan(a)
                        continue
                    if live(a,cal)=='ps5':
                        a.close()
                        ps5_wait(lambda:HALT.exists(),STATUS)
                        continue
                    break
                except Exception as e:
                    if not cal: raise
                    log(f'Paused: {e}. Retrying in 4 seconds.')
                finally:
                    a.close()
                for _ in range(40):
                    if HALT.exists(): return
                    sleep(.1)
                if hasattr(sd,'_terminate') and hasattr(sd,'_initialize'):
                    sd._terminate()
                    sd._initialize()
    finally:
        k.CloseHandle(mutex)
        if not args.background and not args.install and not args.measure and not args.quick:
            try: journal.save()
            except OSError as e: log('Trace unavailable: '+str(e))
    if launch: subprocess.Popen(launch)

if __name__=='__main__':
    code=0
    try: main()
    except KeyboardInterrupt: log('Stopped. Headset level unchanged on exit.')
    except Exception as e:
        log(f'Stopped: {e}')
        code=1
    if _COM:
        # Windows audio objects were used: skip interpreter teardown (comtypes can crash there).
        try: sys.stdout.flush(); sys.stderr.flush()
        except Exception: pass
        os._exit(code)
    sys.exit(code)
